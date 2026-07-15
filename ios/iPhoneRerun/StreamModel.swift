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
    case arkit = "ARKit"
    case dual = "Dual camera"

    var id: String { rawValue }
    var cameraName: String {
        switch self {
        case .arkit: "arkit-rgb"
        case .dual: "rear-dual"
        }
    }

    var videoStreamIDs: [String] {
        switch self {
        // ARKit picks its own camera (wide on every current iPhone), so the
        // advertised video stream must be named for what actually captures.
        case .arkit: [ARKitSource.videoStreamID]
        case .dual: [NodeRuntimeStream.videoWide, NodeRuntimeStream.videoUltraWide]
        }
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

    var mode: CaptureMode = .dual {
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
    private let arkitSource: ARKitSource
    private let multiCamSource: MultiCamSource
    private let imuSource: ImuSource
    private var previousState: NodeRuntimeState?
    private var transitionGeneration = 0
    private var sourceRetryPending = false

    init() {
        let codecConfigIDs = CodecConfigIDAllocator()
        self.codecConfigIDs = codecConfigIDs
        arkitSource = ARKitSource(codecConfigIDs: codecConfigIDs)
        multiCamSource = MultiCamSource(codecConfigIDs: codecConfigIDs)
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
        arkitSource.onCounters = onCounters
        multiCamSource.onCounters = onCounters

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
        switch mode {
        case .arkit: arkitSource
        case .dual: multiCamSource
        }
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
        let supportsArkitDepth = selectedMode == .arkit
            && ARWorldTrackingConfiguration.supportsFrameSemantics(.sceneDepth)
        let supportsLidarDepth = selectedMode == .dual
            && MultiCamSource.lidarCapabilityAvailable()
        let supportsImu = imuSource.isAvailable
        let unavailableDepth = "no LiDAR/sceneDepth on this device"
        let poseDetail = selectedMode == .dual
            ? "requires ARKit capture mode; unavailable while both cameras stream"
            : "requires ARKit capture mode"
        let videoCapabilities = selectedMode.videoStreamIDs.map {
            NodeStreamCapability(streamID: $0, supported: true)
        }
        var optionalCapabilities = [
            NodeStreamCapability(
                streamID: NodeRuntimeStream.pose,
                supported: selectedMode == .arkit,
                detail: selectedMode == .arkit ? "" : poseDetail
            ),
            NodeStreamCapability(
                streamID: NodeRuntimeStream.imu,
                supported: supportsImu,
                detail: supportsImu ? "" : "accelerometer or gyroscope unavailable"
            ),
            NodeStreamCapability(
                streamID: NodeRuntimeStream.depth,
                supported: supportsArkitDepth,
                detail: supportsArkitDepth ? "" : unavailableDepth
            ),
            NodeStreamCapability(
                streamID: NodeRuntimeStream.confidence,
                supported: supportsArkitDepth,
                detail: supportsArkitDepth ? "" : unavailableDepth
            ),
        ]
        if supportsLidarDepth {
            optionalCapabilities.append(NodeStreamCapability(
                streamID: NodeRuntimeStream.depthLidar,
                supported: true
            ))
        }
        let capabilities = NodeCapabilities(streams: videoCapabilities + optionalCapabilities)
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
                    let depthStreamID = selectedMode == .arkit
                        ? NodeRuntimeStream.depth : NodeRuntimeStream.depthLidar
                    let enabled = MultiCamDepthSelection.depthEnabled(
                        in: applied,
                        streamID: depthStreamID
                    )
                    if selectedMode == .arkit {
                        await self?.arkitSource.setDepthEnabled(enabled)
                    } else {
                        await self?.multiCamSource.setDepthEnabled(enabled)
                    }
                },
                onRequestKeyframe: {
                    source.requestKeyframe()
                },
                onProvideCalibration: { [multiCamSource] in
                    guard selectedMode == .dual else { return [] }
                    return await multiCamSource.calibrations()
                }
            )
        )
        guard generation == transitionGeneration else { return }
        self.runtime = runtime
        currentTarget = target
        configureCaptureCallbacks(runtime: runtime, mode: selectedMode, generation: generation)
        let initialApplied = await runtime.appliedConfigurationSnapshot()
        let initialDepthEnabled = MultiCamDepthSelection.depthEnabled(
            in: initialApplied,
            streamID: selectedMode == .arkit
                ? NodeRuntimeStream.depth : NodeRuntimeStream.depthLidar
        )
        if selectedMode == .arkit {
            await arkitSource.setDepthEnabled(initialDepthEnabled)
        } else {
            await multiCamSource.setDepthEnabled(initialDepthEnabled)
        }
        runtime.updateHealth(
            thermalState: Self.currentThermalState(),
            batteryLevel: UIDevice.current.batteryLevel
        )
        appLog.info(
            "model: starting gRPC runtime at \(host):\(port), device=\(deviceID), mode=\(selectedMode.rawValue), video=\(selectedMode.videoStreamIDs.joined(separator: ","))"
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
        multiCamSource.onEncodedSample = {
            [weak runtime] streamID, ptsNs, keyframe, config, data in
            guard mode == .dual else { return }
            runtime?.submitVideoSample(
                streamID: streamID,
                sourceTimestampNs: ptsNs,
                keyframe: keyframe,
                codecConfigId: config,
                payload: data
            )
        }
        multiCamSource.onDepthSample = { [weak runtime] ptsNs, depth in
            guard mode == .dual else { return }
            runtime?.submitDepthSample(sourceTimestampNs: ptsNs, packed: depth)
        }
        multiCamSource.onCalibrationAvailable = { [weak runtime] in
            Task { await runtime?.reportCalibration() }
        }
        let onError: @Sendable (String) -> Void = { [weak self] message in
            Task { @MainActor in
                guard self?.transitionGeneration == generation else { return }
                self?.lastError = message
                self?.scheduleSourceRetry(generation: generation)
            }
        }
        arkitSource.onError = onError
        multiCamSource.onError = onError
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
        // The runtime owns reconnect. In V4 an active local recording must
        // retain its capture callbacks while Bonjour/the coordinator is down.
        guard runtime == nil else { return }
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
        if mode == .dual { samplesEncoded = Int(snapshot.lastSequence) }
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
        case "dual": .dual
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
    func requestKeyframe()
}

extension ARKitSource: CaptureSource {}
