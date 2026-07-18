import AVFoundation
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
}

protocol PreviewRenderTarget: Sendable {
    func activate(generation: UInt64)
    func enqueue(_ sampleBuffer: CMSampleBuffer, generation: UInt64)
    func flush(invalidatedBy generation: UInt64)
}

@Observable
@MainActor
final class PreviewChannel {
    private(set) var hasFrame = false

    @ObservationIgnored private var target: (any PreviewRenderTarget)?
    @ObservationIgnored private var activeGeneration: UInt64?

    func install(_ target: any PreviewRenderTarget) {
        self.target = target
    }

    func uninstall() {
        target = nil
        activeGeneration = nil
        hasFrame = false
    }

    func activate(generation: UInt64) -> (@Sendable (CMSampleBuffer) -> Void)? {
        guard let target else { return nil }
        activeGeneration = generation
        hasFrame = false
        target.activate(generation: generation)
        return { sampleBuffer in target.enqueue(sampleBuffer, generation: generation) }
    }

    func flush(invalidatedBy generation: UInt64) {
        activeGeneration = generation
        target?.flush(invalidatedBy: generation)
        hasFrame = false
    }

    func didDisplayFirstFrame(generation: UInt64) {
        guard generation == activeGeneration, target != nil else { return }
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
    var previewHasFrame: Bool { cameraPreviewChannel.hasFrame }
    var depthPreviewHasFrame: Bool { depthPreviewChannel.hasFrame }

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
    private var sessionSource: (any CaptureSource)?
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
    @ObservationIgnored let cameraPreviewChannel = PreviewChannel()
    @ObservationIgnored let depthPreviewChannel = PreviewChannel()
    @ObservationIgnored private let previewDemo = PreviewDemoSource()
    // Installation tokens reject stale SwiftUI dismantles; preview generations
    // reject already-loaded capture closures and queued renderer work.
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

    private var previewChannels: [PreviewChannel] {
        [cameraPreviewChannel, depthPreviewChannel]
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

        let selectedMode = mode
        let source = activeSource()
        let imuCapabilities = ImuCapabilities(
            available: imuSource.isAvailable,
            attitudeAvailable: imuSource.isAttitudeAvailable
        )
        let capabilities = source.capabilities(imu: imuCapabilities)
        let deviceID = UIDevice.current.identifierForVendor?.uuidString ?? "unknown-device"
        let runtime = NetworkNodeRuntime(
            target: target,
            identity: NodeIdentity(
                nodeID: deviceID,
                model: UIDevice.current.model,
                camera: source.cameraName
            ),
            capabilities: capabilities,
            callbacks: NodeRuntimeCallbacks(
                onStartCapture: { [weak self, imuSource] in
                    await self?.activatePreviewCallbacks(for: source)
                    try await source.start()
                    await self?.setCaptureActive(true)
                    imuSource.start(includeAttitude: source.includeAttitude)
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
                    await self?.applyDepthConfiguration(applied, to: source)
                },
                onRequestKeyframe: {
                    source.requestKeyframe()
                },
                onProvideCalibration: { await source.calibrations() }
            )
        )
        guard generation == transitionGeneration else { return }
        self.runtime = runtime
        sessionSource?.clearRuntimeCallbacks()
        sessionSource = source
        currentTarget = target
        configureCaptureCallbacks(source: source, runtime: runtime, generation: generation)
        let initialApplied = await runtime.appliedConfigurationSnapshot()
        await applyDepthConfiguration(initialApplied, to: source)
        runtime.updateHealth(
            thermalState: Self.currentThermalState(),
            batteryLevel: UIDevice.current.batteryLevel
        )
        appLog.info(
            "model: starting gRPC runtime at \(host):\(port), device=\(deviceID), mode=\(selectedMode.rawValue), video=\(source.videoStreamIDs.joined(separator: ","))"
        )
        await runtime.start()
        guard generation == transitionGeneration else {
            await runtime.stop()
            return
        }
    }

    private func configureCaptureCallbacks(
        source: any CaptureSource,
        runtime: NetworkNodeRuntime,
        generation: Int
    ) {
        let onEncoded: @Sendable () -> Void = { [weak self] in
            Task { @MainActor in
                guard self?.transitionGeneration == generation else { return }
                self?.samplesEncoded += 1
            }
        }
        let onCounters: @Sendable (Int) -> Void = { [weak self] captured in
            Task { @MainActor in
                guard self?.transitionGeneration == generation else { return }
                self?.framesCaptured = captured
            }
        }
        let onError: @Sendable (String) -> Void = { [weak self] message in
            Task { @MainActor in
                guard self?.transitionGeneration == generation else { return }
                self?.lastError = message
                self?.scheduleSourceRetry(generation: generation)
            }
        }
        source.configureRuntimeCallbacks(
            submissions: CaptureRuntimeSubmissions(runtime: runtime),
            onEncoded: onEncoded,
            onCounters: onCounters,
            onError: onError
        )
        imuSource.onSample = { [weak runtime] timestampNs, accel, gyro in
            runtime?.submitImuSample(
                sourceTimestampNs: timestampNs,
                accel: accel,
                gyro: gyro
            )
        }
        imuSource.onAttitude = { [weak runtime] timestampNs, quaternion in
            var attitude = IphoneRerun_V1_DeviceAttitude()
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
        camera: any PreviewRenderTarget,
        depth: any PreviewRenderTarget
    ) -> UInt64 {
        if activePreviewInstallationToken != nil {
            clearPreviewCallbacksAndFlush()
        }
        previewInstallationToken &+= 1
        let installationToken = previewInstallationToken
        activePreviewInstallationToken = installationToken
        for (channel, target) in zip(previewChannels, [camera, depth]) {
            channel.install(target)
        }
        if runtime != nil || PreviewDemoSource.isRequested {
            activatePreviewCallbacks(for: sessionSource)
        }
        return installationToken
    }

    func uninstallPreviewTargets(token: UInt64) {
        guard activePreviewInstallationToken == token else { return }
        // Drop the token before clearing so the demo fixture's
        // keep-alive in clearPreviewCallbacksAndFlush cannot restart.
        activePreviewInstallationToken = nil
        clearPreviewCallbacksAndFlush()
        for channel in previewChannels { channel.uninstall() }
    }

    private func activatePreviewCallbacks(for source: (any CaptureSource)?) {
        previewGeneration &+= 1
        let generation = previewGeneration
        let targets = previewChannels.compactMap { $0.activate(generation: generation) }
        guard targets.count == previewChannels.count else { return }
        if PreviewDemoSource.isRequested {
            source?.clearPreviewTargets()
            previewDemo.start(enqueue: targets[0], depthEnqueue: targets[1])
        } else {
            source?.setPreviewTargets(camera: targets[0], depth: targets[1])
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

    private func applyDepthConfiguration(
        _ applied: IphoneRerun_V1_AppliedConfiguration,
        to source: any CaptureSource
    ) async {
        let enabled = applied.streamEnabled(source.depthStreamID)
        applyDepthEnabledState(enabled)
        await source.setDepthEnabled(enabled)
    }

    private func restartPreviewCallbacksForDepthChange() {
        clearPreviewCallbacksAndFlush(reactivateDemo: false)
        activatePreviewCallbacks(for: sessionSource)
    }

    private func clearPreviewCallbacksAndFlush(reactivateDemo: Bool = true) {
        previewGeneration &+= 1
        let invalidatedGeneration = previewGeneration
        // The renderer token is invalidated synchronously before callback
        // removal, so a capture callback that already loaded its closure can
        // only queue work that the renderer executor will reject.
        for channel in previewChannels {
            channel.flush(invalidatedBy: invalidatedGeneration)
        }
        sessionSource?.clearPreviewTargets()
        previewDemo.stop()
        // The simulator demo fixture survives connect/mode churn for as long
        // as a preview installation is live; device builds compile this out.
        if reactivateDemo, PreviewDemoSource.isRequested,
           activePreviewInstallationToken != nil {
            activatePreviewCallbacks(for: sessionSource)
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
        if let source = sessionSource {
            samplesEncoded = source.samplesEncoded(
                from: snapshot,
                currentValue: samplesEncoded
            )
        }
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
