import AVFoundation
import ARKit
import Foundation
import Observation
import SensorProto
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

struct PreviewRenderTargets {
    let activate: @Sendable (UInt64) -> Void
    let enqueue: @Sendable (CMSampleBuffer, UInt64) -> Void
    let flush: @Sendable (UInt64) -> Void
}

@Observable
@MainActor
final class PreviewPaneState {
    private(set) var hasFrame = false

    @ObservationIgnored private var targets: PreviewRenderTargets?
    @ObservationIgnored private var activeGeneration: UInt64?

    func install(_ targets: PreviewRenderTargets) {
        self.targets = targets
    }

    func uninstall() {
        targets = nil
        activeGeneration = nil
        hasFrame = false
    }

    func activate(generation: UInt64) -> (@Sendable (CMSampleBuffer) -> Void)? {
        guard let targets else { return nil }
        activeGeneration = generation
        hasFrame = false
        targets.activate(generation)
        return { sampleBuffer in targets.enqueue(sampleBuffer, generation) }
    }

    func flush(invalidatedBy generation: UInt64) {
        activeGeneration = generation
        targets?.flush(generation)
        hasFrame = false
    }

    func didDisplayFirstFrame(generation: UInt64) {
        guard generation == activeGeneration, targets != nil else { return }
        hasFrame = true
    }

    func didFlush(generation: UInt64) {
        guard generation == activeGeneration else { return }
        hasFrame = false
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
    var previewHasFrame: Bool { previewPane.hasFrame }
    var depthPreviewHasFrame: Bool { depthPreviewPane.hasFrame }

    var mode: CaptureMode = .dual {
        didSet {
            guard mode != oldValue else { return }
            appLog.info("model: mode -> \(mode.rawValue)")
            clearPreviewCallbacksAndFlush()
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
    private var captureActive = false
    private var depthPreviewEnabled = false
    @ObservationIgnored let previewPane = PreviewPaneState()
    @ObservationIgnored let depthPreviewPane = PreviewPaneState()
    @ObservationIgnored private let previewDemo = PreviewDemoSource()
    @ObservationIgnored private var previewGeneration: UInt64 = 0
    @ObservationIgnored private var previewInstallationToken: UInt64 = 0
    @ObservationIgnored private var activePreviewInstallationToken: UInt64?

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
        clearPreviewCallbacksAndFlush()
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
        let capabilities = NodeCapabilities.captureMode(
            camera: selectedMode.cameraName,
            videoStreamIDs: selectedMode.videoStreamIDs,
            supportsImu: supportsImu,
            supportsMotionAttitude: supportsImu && imuSource.isAttitudeAvailable,
            supportsArkitDepth: supportsArkitDepth,
            supportsLidarDepth: supportsLidarDepth
        )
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
                onStartCapture: { [weak self, imuSource] in
                    await self?.activatePreviewCallbacks(for: selectedMode)
                    try await source.start()
                    await self?.setCaptureActive(true)
                    imuSource.start(includeAttitude: selectedMode == .dual)
                },
                onStopCapture: { [weak self, imuSource] in
                    imuSource.stop()
                    await self?.setCaptureActive(false)
                    await source.stop()
                    await self?.clearPreviewCallbacksAndFlush()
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
                    await self?.applyDepthEnabledState(enabled)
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
        depthPreviewEnabled = initialDepthEnabled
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
        imuSource.onAttitude = { [weak runtime] timestampNs, quaternion in
            guard mode == .dual else { return }
            var attitude = IphoneRerun_V1_CameraPose()
            attitude.quaternionX = quaternion.x
            attitude.quaternionY = quaternion.y
            attitude.quaternionZ = quaternion.z
            attitude.quaternionW = quaternion.w
            runtime?.submitMotionPose(
                sourceTimestampNs: timestampNs,
                attitude: attitude
            )
        }
    }

    func installPreviewTargets(
        camera: PreviewRenderTargets,
        depth: PreviewRenderTargets
    ) -> UInt64 {
        if activePreviewInstallationToken != nil {
            clearPreviewCallbacksAndFlush()
        }
        previewInstallationToken &+= 1
        let installationToken = previewInstallationToken
        activePreviewInstallationToken = installationToken
        previewPane.install(camera)
        depthPreviewPane.install(depth)
        if runtime != nil || PreviewDemoSource.isRequested {
            activatePreviewCallbacks(for: mode)
        }
        return installationToken
    }

    func uninstallPreviewTargets(token: UInt64) {
        guard activePreviewInstallationToken == token else { return }
        // Drop the token before clearing so the demo fixture's
        // keep-alive in clearPreviewCallbacksAndFlush cannot restart.
        activePreviewInstallationToken = nil
        clearPreviewCallbacksAndFlush()
        previewPane.uninstall()
        depthPreviewPane.uninstall()
    }

    private func activatePreviewCallbacks(for mode: CaptureMode) {
        previewGeneration &+= 1
        let generation = previewGeneration
        guard let target = previewPane.activate(generation: generation),
              let depthTarget = depthPreviewPane.activate(generation: generation) else { return }
        if PreviewDemoSource.isRequested {
            arkitSource.onPreviewFrame = nil
            arkitSource.onDepthPreviewFrame = nil
            multiCamSource.onPreviewFrame = nil
            multiCamSource.onDepthPreviewFrame = nil
            previewDemo.start(enqueue: target, depthEnqueue: depthTarget)
        } else {
            arkitSource.onPreviewFrame = mode == .arkit ? target : nil
            arkitSource.onDepthPreviewFrame = mode == .arkit ? depthTarget : nil
            multiCamSource.onPreviewFrame = mode == .dual ? target : nil
            multiCamSource.onDepthPreviewFrame = mode == .dual ? depthTarget : nil
        }
    }

    private func setCaptureActive(_ active: Bool) {
        captureActive = active
    }

    private func applyDepthEnabledState(_ enabled: Bool) {
        guard depthPreviewEnabled != enabled else { return }
        depthPreviewEnabled = enabled
        guard captureActive else { return }
        restartPreviewCallbacksForDepthChange()
    }

    private func restartPreviewCallbacksForDepthChange() {
        previewGeneration &+= 1
        let generation = previewGeneration
        previewPane.flush(invalidatedBy: generation)
        depthPreviewPane.flush(invalidatedBy: generation)
        arkitSource.onPreviewFrame = nil
        arkitSource.onDepthPreviewFrame = nil
        multiCamSource.onPreviewFrame = nil
        multiCamSource.onDepthPreviewFrame = nil
        previewDemo.stop()
        activatePreviewCallbacks(for: mode)
    }

    private func clearPreviewCallbacksAndFlush() {
        previewGeneration &+= 1
        let invalidatedGeneration = previewGeneration
        // The renderer token is invalidated synchronously before callback
        // removal, so a capture callback that already loaded its closure can
        // only queue work that the renderer executor will reject.
        previewPane.flush(invalidatedBy: invalidatedGeneration)
        depthPreviewPane.flush(invalidatedBy: invalidatedGeneration)
        arkitSource.onPreviewFrame = nil
        arkitSource.onDepthPreviewFrame = nil
        multiCamSource.onPreviewFrame = nil
        multiCamSource.onDepthPreviewFrame = nil
        previewDemo.stop()
        // The simulator demo fixture survives connect/mode churn for as long
        // as a preview installation is live; device builds compile this out.
        if PreviewDemoSource.isRequested, activePreviewInstallationToken != nil {
            activatePreviewCallbacks(for: mode)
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
