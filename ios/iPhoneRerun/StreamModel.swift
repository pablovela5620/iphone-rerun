import AVFoundation
import ARKit
import Foundation
import Observation
import StreamCore
import UIKit

enum ClientState: Equatable {
    case discovering
    case runtime(NodeRuntimeState)

    var label: String {
        switch self {
        case .discovering: "discovering"
        case .runtime(.connecting): "connecting"
        case .runtime(.ready): "ready"
        case .runtime(.streaming): "streaming"
        case .runtime(.reconnecting(let delay)): String(format: "reconnecting in %.1fs", delay)
        case .runtime(.error(let message)): "error: \(message)"
        }
    }

    var isStreaming: Bool { self == .runtime(.streaming) }
}

enum CaptureMode: String, CaseIterable, Identifiable {
    case ultraWide = "Ultra-wide"
    case arkit = "ARKit"

    var id: String { rawValue }
    var cameraName: String { self == .ultraWide ? "rear-ultra-wide" : "arkit-rgb" }
    /// ARKit picks its own camera (wide on every current iPhone), so the
    /// advertised video stream must be named for what actually captures.
    var videoStreamID: String {
        self == .ultraWide ? NodeRuntimeStream.videoUltraWide : ARKitSource.videoStreamID
    }
}

/// Wires Bonjour discovery to one generation-guarded capture source and the
/// gRPC runtime. The picker is diagnostic; launch configuration can select
/// the mode without interacting with the phone.
@Observable
@MainActor
final class StreamModel {
    private(set) var clientState: ClientState = .discovering
    private(set) var cameraGranted: Bool?
    private(set) var framesCaptured = 0
    private(set) var samplesEncoded = 0
    private(set) var samplesSent: UInt64 = 0
    private(set) var reconnectCount = 0
    private(set) var epoch: UInt64 = 0
    private(set) var drops: UInt64 = 0
    private(set) var sequence: UInt64 = 0
    private(set) var lastError: String?

    var mode: CaptureMode = .ultraWide {
        didSet {
            guard mode != oldValue else { return }
            appLog.info("model: mode -> \(mode.rawValue)")
            Task { await restartForModeChange() }
        }
    }

    private var discovery: DiscoveryClient?
    private var runtime: NetworkNodeRuntime?
    private var currentTarget: NodeTarget?
    private let codecConfigIDs: CodecConfigIDAllocator
    private let ultraWideSource: CaptureEncoder
    private let arkitSource: ARKitSource
    private let imuSource: ImuSource
    private var previousState: NodeRuntimeState?
    private var transitionGeneration = 0
    private var sourceRetryPending = false

    init() {
        let codecConfigIDs = CodecConfigIDAllocator()
        self.codecConfigIDs = codecConfigIDs
        ultraWideSource = CaptureEncoder(codecConfigIDs: codecConfigIDs)
        arkitSource = ARKitSource(codecConfigIDs: codecConfigIDs)
        imuSource = ImuSource()
    }

    func start() async {
        guard discovery == nil else { return }
        UIDevice.current.isBatteryMonitoringEnabled = true
        if let override = Self.launchModeOverride() { mode = override }

        let granted = await AVCaptureDevice.requestAccess(for: .video)
        cameraGranted = granted
        guard granted else {
            lastError = "camera permission denied"
            appLog.error("model: camera permission denied")
            return
        }

        let onCounters: @Sendable (Int) -> Void = { [weak self] captured in
            Task { @MainActor in self?.framesCaptured = captured }
        }
        ultraWideSource.onCounters = onCounters
        arkitSource.onCounters = onCounters

        let discovery = DiscoveryClient()
        self.discovery = discovery
        discovery.onResolved = { [weak self] host, port in
            Task { @MainActor in await self?.connect(host: host, port: port) }
        }
        discovery.onLost = { [weak self] in
            Task { @MainActor in await self?.coordinatorLost() }
        }
        discovery.start()
    }

    private func activeSource() -> any CaptureSource {
        mode == .ultraWide ? ultraWideSource : arkitSource
    }

    private func connect(host: String, port: Int) async {
        let target = NodeTarget(host: host, port: port)
        guard target != currentTarget || runtime == nil else { return }
        transitionGeneration += 1
        let generation = transitionGeneration
        let previousRuntime = runtime
        currentTarget = nil
        if let previousRuntime {
            await previousRuntime.stop()
            guard generation == transitionGeneration else { return }
            if runtime === previousRuntime { runtime = nil }
        }

        let source = activeSource()
        let selectedMode = mode
        let supportsDepth = selectedMode == .arkit
            && ARWorldTrackingConfiguration.supportsFrameSemantics(.sceneDepth)
        let supportsImu = imuSource.isAvailable
        let unavailableDepth = "no LiDAR/sceneDepth on this device"
        let capabilities = NodeCapabilities(streams: [
            NodeStreamCapability(streamID: selectedMode.videoStreamID, supported: true),
            NodeStreamCapability(
                streamID: NodeRuntimeStream.pose,
                supported: selectedMode == .arkit,
                detail: selectedMode == .arkit ? "" : "requires ARKit capture mode"
            ),
            NodeStreamCapability(
                streamID: NodeRuntimeStream.imu,
                supported: supportsImu,
                detail: supportsImu ? "" : "accelerometer or gyroscope unavailable"
            ),
            NodeStreamCapability(
                streamID: NodeRuntimeStream.depth,
                supported: supportsDepth,
                detail: supportsDepth ? "" : unavailableDepth
            ),
            NodeStreamCapability(
                streamID: NodeRuntimeStream.confidence,
                supported: supportsDepth,
                detail: supportsDepth ? "" : unavailableDepth
            ),
        ])
        let deviceID = UIDevice.current.identifierForVendor?.uuidString ?? "unknown-device"
        let runtime = NetworkNodeRuntime(
            target: target,
            identity: NodeIdentity(
                nodeID: deviceID,
                model: UIDevice.current.model,
                camera: selectedMode.cameraName
            ),
            capabilities: capabilities,
            callbacks: NodeRuntimeCallbacks(
                onStartCapture: { [imuSource] in
                    try await source.start()
                    imuSource.start()
                },
                onStopCapture: { [imuSource] in
                    imuSource.stop()
                    await source.stop()
                },
                onStateChange: { [weak self] snapshot in
                    Task { @MainActor in
                        guard self?.transitionGeneration == generation else { return }
                        self?.apply(snapshot)
                    }
                },
                onConfigurationChange: { [weak self] applied in
                    guard selectedMode == .arkit else { return }
                    let enabled = applied.streams.first {
                        $0.streamID == NodeRuntimeStream.depth
                    }?.enabled == true
                    await self?.arkitSource.setDepthEnabled(enabled)
                }
            )
        )
        guard generation == transitionGeneration else { return }
        self.runtime = runtime
        currentTarget = target
        configureCaptureCallbacks(runtime: runtime, mode: selectedMode, generation: generation)
        runtime.updateHealth(
            thermalState: Self.currentThermalState(),
            batteryLevel: UIDevice.current.batteryLevel
        )
        appLog.info(
            "model: starting gRPC runtime at \(host):\(port), device=\(deviceID), mode=\(selectedMode.rawValue), video=\(selectedMode.videoStreamID)"
        )
        await runtime.start()
        guard generation == transitionGeneration else {
            await runtime.stop()
            return
        }
    }

    private func configureCaptureCallbacks(
        runtime: NetworkNodeRuntime,
        mode: CaptureMode,
        generation: Int
    ) {
        ultraWideSource.onEncodedSample = { [weak runtime, weak self] ptsNs, keyframe, config, data in
            guard mode == .ultraWide else { return }
            runtime?.submitVideoSample(
                sourceTimestampNs: ptsNs,
                keyframe: keyframe,
                codecConfigId: config,
                payload: data
            )
            Task { @MainActor in
                guard self?.transitionGeneration == generation else { return }
                self?.samplesEncoded += 1
            }
        }
        arkitSource.onEncodedSample = { [weak runtime, weak self] ptsNs, keyframe, config, data, metadata in
            guard mode == .arkit else { return }
            runtime?.submitArkitFrame(
                sourceTimestampNs: ptsNs,
                keyframe: keyframe,
                codecConfigId: config,
                payload: data,
                pose: metadata.pose,
                intrinsics: metadata.intrinsics,
                depth: metadata.depth
            )
            Task { @MainActor in
                guard self?.transitionGeneration == generation else { return }
                self?.samplesEncoded += 1
            }
        }
        let onError: @Sendable (String) -> Void = { [weak self] message in
            Task { @MainActor in
                guard self?.transitionGeneration == generation else { return }
                self?.lastError = message
                self?.scheduleSourceRetry(generation: generation)
            }
        }
        ultraWideSource.onError = onError
        arkitSource.onError = onError
        imuSource.onSample = { [weak runtime] timestampNs, accel, gyro in
            runtime?.submitImuSample(
                sourceTimestampNs: timestampNs,
                accel: accel,
                gyro: gyro
            )
        }
    }

    private func restartForModeChange() async {
        framesCaptured = 0
        samplesEncoded = 0
        guard let target = currentTarget else { return }
        currentTarget = nil
        await connect(host: target.host, port: target.port)
    }

    private func scheduleSourceRetry(generation: Int) {
        guard runtime != nil, !sourceRetryPending else { return }
        sourceRetryPending = true
        Task { @MainActor in
            try? await Task.sleep(for: .seconds(5))
            self.sourceRetryPending = false
            guard generation == self.transitionGeneration,
                  let target = self.currentTarget else { return }
            appLog.info("model: retrying failed capture source")
            self.currentTarget = nil
            await self.connect(host: target.host, port: target.port)
        }
    }

    private func coordinatorLost() async {
        transitionGeneration += 1
        let generation = transitionGeneration
        currentTarget = nil
        let lostRuntime = runtime
        if let lostRuntime {
            await lostRuntime.stop()
            guard generation == transitionGeneration else { return }
            if runtime === lostRuntime { runtime = nil }
        }
        guard generation == transitionGeneration else { return }
        ultraWideSource.onEncodedSample = nil
        arkitSource.onEncodedSample = nil
        clientState = .discovering
    }

    private func apply(_ snapshot: NodeRuntimeSnapshot) {
        runtime?.updateHealth(
            thermalState: Self.currentThermalState(),
            batteryLevel: UIDevice.current.batteryLevel
        )
        if case .reconnecting = snapshot.state, previousState != snapshot.state {
            reconnectCount += 1
        }
        previousState = snapshot.state
        clientState = .runtime(snapshot.state)
        samplesSent = snapshot.samplesSent
        epoch = snapshot.epoch
        drops = snapshot.drops
        sequence = snapshot.lastSequence
        if case .error(let message) = snapshot.state { lastError = message }
    }

    private static func launchModeOverride(
        processInfo: ProcessInfo = .processInfo
    ) -> CaptureMode? {
        let arguments = processInfo.arguments
        if let index = arguments.firstIndex(of: "--capture-mode"),
           arguments.indices.contains(index + 1) {
            return parseMode(arguments[index + 1])
        }
        if let value = processInfo.environment["IPHONE_RERUN_CAPTURE_MODE"] {
            return parseMode(value)
        }
        return nil
    }

    private static func parseMode(_ value: String) -> CaptureMode? {
        switch value.lowercased() {
        case "arkit": .arkit
        case "ultrawide", "ultra-wide": .ultraWide
        default: nil
        }
    }

    private static func currentThermalState() -> NodeThermalState {
        switch ProcessInfo.processInfo.thermalState {
        case .nominal: .nominal
        case .fair: .fair
        case .serious: .serious
        case .critical: .critical
        @unknown default: .serious
        }
    }
}

protocol CaptureSource: AnyObject, Sendable {
    func start() async throws
    func stop() async
}

extension CaptureEncoder: CaptureSource {}
extension ARKitSource: CaptureSource {}
