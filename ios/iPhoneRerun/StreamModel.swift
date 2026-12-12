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
    private(set) var framesCaptured = 0, reconnectCount = 0, samplesSent: UInt64 = 0
    private(set) var lastError: String?, captureActive = false

    var mode: CaptureMode = .dual {
        didSet {
            guard mode != oldValue else { return }
            appLog.info("model: mode -> \(mode.rawValue)")
            framesCaptured = 0
            if let target = currentTarget { currentTarget = nil; Task { await connect(host: target.0, port: target.1) } }
        }
    }

    private let arkit = ARKitSource(), multiCam = MultiCamSource(), imu = ImuSource()
    private var discovery: DiscoveryClient?, runtime: NetworkNodeRuntime?, currentTarget: (String, Int)?
    private var previousState: NodeRuntimeState?, generation = 0, retryPending = false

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
        arkit.setCallbacks(frame: isArkit ? { [weak rt] ts, kf, d, w, dep in rt?.submitArkitFrame(sourceNs: ts, keyframe: kf, payload: d, world: w, depth: dep) } : nil,
                           counters: isArkit ? onCounters : nil, error: isArkit ? onError : nil)
        multiCam.setCallbacks(video: isArkit ? nil : { [weak rt] cam, ts, kf, d in rt?.submitVideo(camera: cam, sourceNs: ts, keyframe: kf, payload: d) },
                              depth: isArkit ? nil : { [weak rt] ts, d in rt?.submitDepth(sourceNs: ts, packed: d) },
                              calibration: isArkit ? nil : { [weak rt] in Task { await rt?.reportCalibration() } },
                              counters: isArkit ? nil : onCounters, error: isArkit ? nil : onError)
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
            guard gen == self.generation, let target = self.currentTarget else { return }
            appLog.info("model: retrying failed capture source")
            self.currentTarget = nil; await self.connect(host: target.0, port: target.1)
        }
    }

    private static func launchModeOverride() -> CaptureMode? {
        let args = ProcessInfo.processInfo.arguments
        let raw = args.firstIndex(of: "--capture-mode").flatMap { args.indices.contains($0 + 1) ? args[$0 + 1] : nil }
            ?? ProcessInfo.processInfo.environment["IPHONE_RERUN_CAPTURE_MODE"]
        return raw.flatMap { switch $0.lowercased() { case "arkit": .arkit; case "dual": .dual; default: nil } }
    }
}
