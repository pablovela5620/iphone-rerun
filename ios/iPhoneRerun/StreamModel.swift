import AVFoundation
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
}

/// Wires Bonjour discovery to one generation-guarded capture source and the
/// capture runtime. The picker is diagnostic; launch configuration can select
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
    private var sessionSource: (any CaptureSource)?
    private var currentTarget: NodeTarget?
    private let codecConfigIDs: CodecConfigIDAllocator
    private let arkitSource: ARKitSource
    private let multiCamSource: MultiCamSource
    private let imuSource: ImuSource
    private var previousState: NodeRuntimeState?
    private var transitionGeneration = 0
    private var sourceRetryPending = false
    private(set) var captureActive = false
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

        let selectedMode = mode
        let source = activeSource()
        let imuCapabilities = ImuCapabilities(
            available: imuSource.isAvailable,
            attitudeAvailable: imuSource.isAttitudeAvailable
        )
        let capabilities = source.capabilities(imu: imuCapabilities)
        let deviceID = UserDefaults.standard.string(forKey: "phoneName") ?? UIDevice.current.identifierForVendor?.uuidString ?? "unknown-device"
        let runtime = NetworkNodeRuntime(
            target: target,
            identity: NodeIdentity(
                nodeID: deviceID,
                model: UserDefaults.standard.string(forKey: "phoneName") ?? UIDevice.current.model,
                camera: source.cameraName
            ),
            capabilities: capabilities,
            callbacks: NodeRuntimeCallbacks(
                onStartCapture: { [weak self, imuSource] in
                    try await source.start()
                    await self?.setCaptureActive(true)
                    imuSource.start(includeAttitude: source.includeAttitude)
                },
                onStopCapture: { [weak self, imuSource] in
                    imuSource.stop()
                    await self?.setCaptureActive(false)
                    await source.stop()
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
        appLog.info(
            "model: starting capture runtime at \(host):\(port), device=\(deviceID), mode=\(selectedMode.rawValue), video=\(source.videoStreamIDs.joined(separator: ","))"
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
            var attitude = DeviceAttitude()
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

    func resumeCapture() {
        guard captureActive else { return }
        if mode == .arkit { arkitSource.resumeCamera() }
        else { sessionSource?.requestKeyframe() }
    }

    private func setCaptureActive(_ active: Bool) {
        captureActive = active
    }

    private func applyDepthConfiguration(
        _ applied: AppliedConfiguration,
        to source: any CaptureSource
    ) async {
        let enabled = applied.streamEnabled(source.depthStreamID)
        await source.setDepthEnabled(enabled)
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

}
