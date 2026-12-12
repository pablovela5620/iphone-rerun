import AVFoundation
import Foundation
import Observation
import StreamCore
import UIKit

enum ClientState: Equatable {
    case discovering, runtime(NodeRuntimeState)
    var label: String {
        switch self {
        case .discovering: "discovering"
        case .runtime(.connecting): "connecting"
        case .runtime(.ready): "ready"
        case .runtime(.streaming): "streaming"
        case .runtime(.reconnecting(let d)): String(format: "reconnecting in %.1fs", d)
        case .runtime(.error(let m)): "error: \(m)"
        }
    }
}

enum CaptureMode: String, CaseIterable, Identifiable {
    case arkit = "ARKit", dual = "Dual camera"
    var id: String { rawValue }
}

@Observable
@MainActor
final class StreamModel {
    private(set) var clientState: ClientState = .discovering
    private(set) var cameraGranted: Bool?
    private(set) var framesCaptured = 0
    private(set) var reconnectCount = 0
    private(set) var samplesSent: UInt64 = 0
    private(set) var lastError: String?
    private(set) var captureActive = false

    var mode: CaptureMode = .dual {
        didSet {
            guard mode != oldValue else { return }
            appLog.info("model: mode -> \(mode.rawValue)")
            framesCaptured = 0
            if let target = currentTarget { currentTarget = nil; Task { await connect(host: target.0, port: target.1) } }
        }
    }

    @ObservationIgnored private let arkit = ARKitSource()
    @ObservationIgnored private let multiCam = MultiCamSource()
    @ObservationIgnored private let imu = ImuSource()
    @ObservationIgnored private var discovery: DiscoveryClient?
    @ObservationIgnored private var runtime: NetworkNodeRuntime?
    @ObservationIgnored private var currentTarget: (String, Int)?
    @ObservationIgnored private var previousState: NodeRuntimeState?
    @ObservationIgnored private var generation = 0
    @ObservationIgnored private var retryPending = false

    func start() async {
        guard discovery == nil else { return }
        UIDevice.current.isBatteryMonitoringEnabled = true
        if let m = Self.launchModeOverride() { mode = m }
        let granted = await AVCaptureDevice.requestAccess(for: .video)
        cameraGranted = granted
        guard granted else { lastError = "camera permission denied"; appLog.error("model: camera permission denied"); return }
        let d = DiscoveryClient(); discovery = d
        d.onResolved = { [weak self] h, p in Task { @MainActor in await self?.connect(host: h, port: p) } }
        d.onLost = { [weak self] in Task { @MainActor in if self?.runtime == nil { self?.clientState = .discovering } } }
        d.start()
    }

    func resumeCapture() {
        guard captureActive else { return }
        if mode == .arkit { arkit.resumeCamera() } else { multiCam.requestKeyframe() }
    }

    private func connect(host: String, port: Int) async {
        if let cur = currentTarget, cur == (host, port), runtime != nil { return }
        // Keep active local capture running if Bonjour resolves a different address on coordinator restart.
        if let runtime, captureActive {
            currentTarget = (host, port)
            await runtime.updateTarget(host: host, port: port)
            return
        }
        generation += 1; let gen = generation
        let prev = runtime; currentTarget = nil
        if let prev {
            await prev.stop()
            guard gen == generation else { return }
            if runtime === prev { runtime = nil }
        }
        let isArkit = mode == .arkit
        let nameOverride = UserDefaults.standard.string(forKey: "phoneName")
        let deviceID = nameOverride ?? UIDevice.current.identifierForVendor?.uuidString ?? "unknown-device"
        let identity = NodeIdentity(
            nodeID: deviceID, model: nameOverride ?? UIDevice.current.model,
            camera: isArkit ? "arkit-rgb" : "rear-dual",
            hasDepth: isArkit ? ARKitSource.supportsDepth : MultiCamSource.supportsDepth
        )
        let rt = NetworkNodeRuntime(host: host, port: port, identity: identity, callbacks: NodeRuntimeCallbacks(
            onStartCapture: { [weak self, arkit, multiCam, imu] in
                if isArkit { try await arkit.start() } else { try await multiCam.start() }
                await MainActor.run { self?.captureActive = true }
                imu.start(includeAttitude: !isArkit)
            },
            onStopCapture: { [weak self, arkit, multiCam, imu] in
                imu.stop()
                await MainActor.run { self?.captureActive = false }
                if isArkit { await arkit.stop() } else { await multiCam.stop() }
            },
            onStateChange: { [weak self] st, samples in
                Task { @MainActor in
                    guard let self, self.generation == gen else { return }
                    if case .reconnecting = st, self.previousState != st { self.reconnectCount += 1 }
                    self.previousState = st; self.clientState = .runtime(st); self.samplesSent = samples
                    if case .error(let m) = st { self.lastError = m }
                }
            },
            onRequestKeyframe: { [arkit, multiCam] in if isArkit { arkit.requestKeyframe() } else { multiCam.requestKeyframe() } },
            onProvideCalibration: { [multiCam] in isArkit ? [] : await multiCam.calibrations() }
        ))
        guard gen == generation else { return }
        runtime = rt; currentTarget = (host, port)
        let onCounters: @Sendable (Int) -> Void = { [weak self] n in Task { @MainActor in if self?.generation == gen { self?.framesCaptured = n } } }
        let onError: @Sendable (String) -> Void = { [weak self] m in Task { @MainActor in if self?.generation == gen { self?.lastError = m; self?.scheduleRetry(gen) } } }
        if isArkit {
            arkit.setCallbacks(frame: { [weak rt] ts, kf, d, w, dep in rt?.submitArkitFrame(sourceNs: ts, keyframe: kf, payload: d, world: w, depth: dep) },
                               counters: onCounters, error: onError)
            multiCam.setCallbacks(video: nil, depth: nil, calibration: nil, counters: nil, error: nil)
        } else {
            arkit.setCallbacks(frame: nil, counters: nil, error: nil)
            multiCam.setCallbacks(video: { [weak rt] cam, ts, kf, d in rt?.submitVideo(camera: cam, sourceNs: ts, keyframe: kf, payload: d) },
                                  depth: { [weak rt] ts, d in rt?.submitDepth(sourceNs: ts, packed: d) },
                                  calibration: { [weak rt] in Task { await rt?.reportCalibration() } },
                                  counters: onCounters, error: onError)
        }
        imu.setCallbacks(sample: { [weak rt] ts, a, g in rt?.submitImu(sourceNs: ts, accel: a, gyro: g) },
                         attitude: { [weak rt] ts, q in rt?.submitAttitude(sourceNs: ts, quaternion: q) })
        appLog.info("model: starting runtime at \(host):\(port), device=\(deviceID), mode=\(mode.rawValue)")
        await rt.start()
        if gen != generation { await rt.stop() }
    }

    private func scheduleRetry(_ gen: Int) {
        guard runtime != nil, !retryPending else { return }
        retryPending = true
        Task { @MainActor in
            try? await Task.sleep(for: .seconds(5))
            self.retryPending = false
            guard gen == self.generation else { return }
            if self.captureActive {
                // Recover camera without stopping runtime so the active archive stays open.
                appLog.info("model: retrying failed capture source in place")
                do {
                    if self.mode == .arkit { try await self.arkit.start() } else { try await self.multiCam.start() }
                } catch { self.lastError = error.localizedDescription }
            } else if let target = self.currentTarget {
                appLog.info("model: retrying failed capture source")
                self.currentTarget = nil; await self.connect(host: target.0, port: target.1)
            }
        }
    }

    private static func launchModeOverride() -> CaptureMode? {
        let args = ProcessInfo.processInfo.arguments
        let raw = args.firstIndex(of: "--capture-mode").flatMap { args.indices.contains($0 + 1) ? args[$0 + 1] : nil }
            ?? ProcessInfo.processInfo.environment["IPHONE_RERUN_CAPTURE_MODE"]
        return raw.flatMap { switch $0.lowercased() { case "arkit": .arkit; case "dual": .dual; default: nil } }
    }
}
