import Foundation
import GRPCCore
import GRPCNIOTransportHTTP2
import LocalRecorder
import SensorProto
import Synchronization

public struct NodeTarget: Sendable, Equatable {
    public var host: String
    public var port: Int

    public init(host: String, port: Int) {
        self.host = host
        self.port = port
    }
}

public struct NodeIdentity: Sendable, Equatable {
    public var nodeID: String
    public var model: String
    public var camera: String

    public init(nodeID: String, model: String, camera: String) {
        self.nodeID = nodeID
        self.model = model
        self.camera = camera
    }
}

public enum NodeRuntimeState: Sendable, Equatable {
    case connecting
    case ready
    case streaming
    case reconnecting(delay: Double)
    case error(String)
}

public enum NodeThermalState: Sendable, Equatable {
    case nominal, fair, serious, critical

    fileprivate var protobuf: IphoneRerun_V1_ThermalState {
        switch self {
        case .nominal: .nominal
        case .fair: .fair
        case .serious: .serious
        case .critical: .critical
        }
    }
}

public struct NodeRuntimeSnapshot: Sendable, Equatable {
    public var state: NodeRuntimeState
    public var samplesSent: UInt64
    public var drops: UInt64
    public var epoch: UInt64
    public var lastSequence: UInt64
    public var poseDrops: UInt64
    public var poseLastSequence: UInt64

    public init(
        state: NodeRuntimeState,
        samplesSent: UInt64,
        drops: UInt64,
        epoch: UInt64,
        lastSequence: UInt64,
        poseDrops: UInt64 = 0,
        poseLastSequence: UInt64 = 0
    ) {
        self.state = state
        self.samplesSent = samplesSent
        self.drops = drops
        self.epoch = epoch
        self.lastSequence = lastSequence
        self.poseDrops = poseDrops
        self.poseLastSequence = poseLastSequence
    }
}

public struct NodeRuntimeCallbacks: Sendable {
    public var onStartCapture: @Sendable () async throws -> Void
    public var onStopCapture: @Sendable () async -> Void
    public var onStateChange: @Sendable (NodeRuntimeSnapshot) -> Void
    public var onConfigurationChange: @Sendable (IphoneRerun_V1_AppliedConfiguration) async -> Void
    public var onRequestKeyframe: @Sendable () -> Void
    public var onProvideCalibration: @Sendable () async -> [IphoneRerun_V1_CameraCalibration]

    public init(
        onStartCapture: @escaping @Sendable () async throws -> Void = {},
        onStopCapture: @escaping @Sendable () async -> Void = {},
        onStateChange: @escaping @Sendable (NodeRuntimeSnapshot) -> Void = { _ in },
        onConfigurationChange: @escaping @Sendable (
            IphoneRerun_V1_AppliedConfiguration
        ) async -> Void = { _ in },
        onRequestKeyframe: @escaping @Sendable () -> Void = {},
        onProvideCalibration: @escaping @Sendable () async -> [IphoneRerun_V1_CameraCalibration] = { [] }
    ) {
        self.onStartCapture = onStartCapture
        self.onStopCapture = onStopCapture
        self.onStateChange = onStateChange
        self.onConfigurationChange = onConfigurationChange
        self.onRequestKeyframe = onRequestKeyframe
        self.onProvideCalibration = onProvideCalibration
    }
}

private struct VideoStreamState {
    var nextSequence: UInt64 = 1
    var queue: BoundedSampleQueue<IphoneRerun_V1_VideoSample>
}

private struct CaptureState: ~Copyable {
    var active = false
    var poseEnabled = false
    var imuEnabled = false
    var depthEnabled = false
    var confidenceEnabled = false
    var nodeID = ""
    var sessionID = ""
    var epoch: UInt64 = 0
    var nextPoseSequence: UInt64 = 1
    var nextPoseCaptureID: UInt64 = 1
    var nextImuSequence: UInt64 = 1
    var nextImuCaptureID: UInt64 = 1
    var nextDepthSequence: UInt64 = 1
    var nextConfidenceSequence: UInt64 = 1
    var nextCaptureID: UInt64 = 1
    var videoStates: [String: VideoStreamState] = [:]
    var poseQueue: BoundedSampleQueue<IphoneRerun_V1_PoseSample>?
    var imuQueue: BoundedSampleQueue<IphoneRerun_V1_ImuSample>?
    var depthQueue: BoundedSampleQueue<IphoneRerun_V1_DepthSample>?
    var confidenceQueue: BoundedSampleQueue<IphoneRerun_V1_ConfidenceSample>?
}

private final class CaptureSubmissionBarrier: @unchecked Sendable {
    private let condition = NSCondition()
    private var accepting = false
    private var inFlight = 0

    func activate() {
        condition.lock()
        accepting = true
        condition.unlock()
    }

    func begin() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        guard accepting else { return false }
        inFlight += 1
        return true
    }

    func end() {
        condition.lock()
        inFlight -= 1
        if inFlight == 0 { condition.broadcast() }
        condition.unlock()
    }

    func stopAndWait() {
        condition.lock()
        accepting = false
        while inFlight > 0 { condition.wait() }
        condition.unlock()
    }
}

private struct RuntimeMetrics: ~Copyable {
    var samplesSent: UInt64 = 0
    var videoDiscardedDrops: [String: UInt64] = [:]
    var poseDiscardedDrops: UInt64 = 0
    var videoLastSequences: [String: UInt64] = [:]
    var poseLastSequence: UInt64 = 0
    var imuDiscardedDrops: UInt64 = 0
    var imuLastSequence: UInt64 = 0
    var depthDiscardedDrops: UInt64 = 0
    var depthLastSequence: UInt64 = 0
    var confidenceDiscardedDrops: UInt64 = 0
    var confidenceLastSequence: UInt64 = 0
    var lastCaptureToSendNs: Int64 = 0
    var lastError = ""
    var epochStartedNs: Int64 = 0
    var lastLiveSubmitNs: Int64 = 0
}

private struct RuntimeHealth: ~Copyable {
    var thermalState: NodeThermalState = .nominal
    var batteryLevel: Float = -1
}

private struct SenderTeardown {
    let finish: () -> Void
    let cancel: () -> Void
    let waitForResult: () async -> Void
}

private final class SenderTeardownWaiter: Sendable {
    private let continuation: Mutex<CheckedContinuation<Void, Never>?>

    init(_ continuation: CheckedContinuation<Void, Never>) {
        self.continuation = Mutex(continuation)
    }

    func resume() {
        let pending = continuation.withLock { continuation in
            defer { continuation = nil }
            return continuation
        }
        pending?.resume()
    }
}

private func waitForSenderResult(
    _ task: Task<Void, Never>?,
    timeout: Duration = .seconds(2)
) async {
    guard let task else { return }
    await withCheckedContinuation { continuation in
        let waiter = SenderTeardownWaiter(continuation)
        Task {
            _ = await task.result
            waiter.resume()
        }
        Task {
            try? await Task.sleep(for: timeout)
            waiter.resume()
        }
    }
}

private enum NodeRuntimeError: Error, CustomStringConvertible {
    case connectionEnded
    case expectedWelcome
    case versionMismatch(String)

    var description: String {
        switch self {
        case .connectionEnded: "control RPC ended"
        case .expectedWelcome: "coordinator did not send Welcome first"
        case .versionMismatch(let message): message
        }
    }
}

/// Owns the node's single gRPC channel and coordinator-authorized lifecycle.
public actor NodeRuntime<Transport: ClientTransport> {
    public static var defaultVideoCapacity: Int { 60 }
    public static var defaultPoseCapacity: Int { 60 }
    public static var defaultImuCapacity: Int { 512 }
    public static var poseStreamID: String { NodeRuntimeStream.pose }
    public static var imuStreamID: String { NodeRuntimeStream.imu }
    public static var depthStreamID: String { NodeRuntimeStream.depth }
    public static var confidenceStreamID: String { NodeRuntimeStream.confidence }

    /// Logical identities of all advertised video streams, in capability order.
    public nonisolated let videoStreamIDs: [String]
    /// The first advertised video stream, used by ARKit capture submission.
    public nonisolated let primaryVideoStreamID: String
    /// Advertised depth stream for this capture mode.
    public nonisolated let activeDepthStreamID: String
    /// Advertised pose stream for this capture mode.
    public nonisolated let activePoseStreamID: String

    private let identity: NodeIdentity
    private let capabilities: NodeCapabilities
    private let callbacks: NodeRuntimeCallbacks
    private let epochStore: any EpochStore
    private let transportFactory: @Sendable () async throws -> Transport
    private let videoCapacity: Int
    private let poseCapacity: Int
    private let imuCapacity: Int
    private let statusInterval: Duration
    private let slowRetryDelay: Double
    private let captureState: Mutex<CaptureState>
    private let captureSubmissionBarrier = CaptureSubmissionBarrier()
    private let metrics = Mutex(RuntimeMetrics())
    private let health = Mutex(RuntimeHealth())
    private let recordingStorageRoot: URL?
    private let recordingDefaults: UserDefaults?

    private var state: NodeRuntimeState = .connecting
    private var sessionID = ""
    private var epoch: UInt64 = 0
    private var streaming = false
    private var stopping = false
    private var captureGeneration: UInt64 = 0
    private var captureStartTask: Task<Void, Error>?
    private var calibrationTask: Task<Void, Never>?
    private var welcomed = false
    private var appliedConfiguration: IphoneRerun_V1_AppliedConfiguration
    private var backoff: BackoffSchedule
    private var client: GRPCClient<Transport>?
    private var lifecycleTask: Task<Void, Never>?
    private var connectionRunner: Task<Void, Error>?
    private var videoTasks: [String: Task<Void, Never>] = [:]
    private var poseTask: Task<Void, Never>?
    private var imuTask: Task<Void, Never>?
    private var depthTask: Task<Void, Never>?
    private var confidenceTask: Task<Void, Never>?
    private var controlContinuation: AsyncStream<IphoneRerun_V1_NodeMessage>.Continuation?
    private var transferTask: Task<Void, Never>?
    private var recorder: RecorderActor?
    nonisolated(unsafe) private var recorderIngress: RecorderIngress?

    public init(
        identity: NodeIdentity,
        capabilities: NodeCapabilities? = nil,
        videoCapacity: Int = NodeRuntime.defaultVideoCapacity,
        poseCapacity: Int = NodeRuntime.defaultPoseCapacity,
        imuCapacity: Int = NodeRuntime.defaultImuCapacity,
        statusInterval: Duration = .seconds(1),
        slowRetryDelay: Double = 30,
        backoff: BackoffSchedule = BackoffSchedule(),
        epochStore: (any EpochStore)? = nil,
        callbacks: NodeRuntimeCallbacks = NodeRuntimeCallbacks(),
        recordingStorageRoot: URL? = nil,
        recordingDefaults: UserDefaults? = nil,
        transportFactory: @escaping @Sendable () async throws -> Transport
    ) {
        self.identity = identity
        let defaultCapabilities = NodeCapabilities(streams: [
            NodeStreamCapability(streamID: NodeRuntimeStream.videoUltraWide, supported: true),
            NodeStreamCapability(
                streamID: Self.poseStreamID,
                supported: identity.camera == "arkit-rgb",
                detail: identity.camera == "arkit-rgb" ? "" : "requires ARKit capture mode"
            ),
        ])
        let resolvedCapabilities = capabilities ?? defaultCapabilities
        let videoStreamIDs = resolvedCapabilities.videoStreamIDs
        let primaryVideoStreamID = videoStreamIDs.first ?? NodeRuntimeStream.videoUltraWide
        let supportedPoseStreams = resolvedCapabilities.streams.filter {
            $0.supported && $0.streamID.hasPrefix(NodeRuntimeStream.posePrefix)
        }
        precondition(
            supportedPoseStreams.count <= 1,
            "capture mode advertised multiple supported pose streams"
        )
        let activePoseStreamID = supportedPoseStreams.first?.streamID
            ?? (identity.camera == "rear-dual" ? NodeRuntimeStream.poseMotion : NodeRuntimeStream.pose)
        let supportedDepthStreams = resolvedCapabilities.streams.filter {
            $0.supported && $0.streamID.hasPrefix(NodeRuntimeStream.depthPrefix)
        }
        precondition(
            supportedDepthStreams.count <= 1,
            "capture mode advertised multiple supported depth streams"
        )
        let activeDepthStreamID = supportedDepthStreams.first?.streamID
            ?? NodeRuntimeStream.depth
        self.capabilities = resolvedCapabilities
        self.appliedConfiguration = resolvedCapabilities.initialAppliedConfiguration()
        self.videoStreamIDs = videoStreamIDs
        self.primaryVideoStreamID = primaryVideoStreamID
        self.activeDepthStreamID = activeDepthStreamID
        self.activePoseStreamID = activePoseStreamID
        self.videoCapacity = videoCapacity
        self.poseCapacity = poseCapacity
        self.imuCapacity = imuCapacity
        self.statusInterval = statusInterval
        self.slowRetryDelay = slowRetryDelay
        self.backoff = backoff
        self.epochStore = epochStore ?? UserDefaultsEpochStore(
            key: "StreamCore.lastUsedEpoch.\(identity.nodeID)",
            migratingLegacyKeys: [
                NodeRuntimeStream.videoWide,
                NodeRuntimeStream.videoUltraWide,
            ].map {
                "StreamCore.lastUsedEpoch.\(identity.nodeID).\($0)"
            }
        )
        self.callbacks = callbacks
        self.recordingStorageRoot = recordingStorageRoot
        self.recordingDefaults = recordingDefaults
        self.transportFactory = transportFactory
        self.captureState = Mutex(CaptureState(nodeID: identity.nodeID))
    }

    public func start() {
        guard lifecycleTask == nil else { return }
        stopping = false
        transition(to: .connecting)
        lifecycleTask = Task { await self.connectionLoop() }
    }

    public func appliedConfigurationSnapshot() -> IphoneRerun_V1_AppliedConfiguration {
        appliedConfiguration
    }

    public func reportCalibration() async {
        let calibrationEpoch = epoch
        let calibrationSessionID = sessionID
        let cameras = await callbacks.onProvideCalibration()
        guard !cameras.isEmpty else { return }
        sendCalibration(
            cameras,
            epoch: calibrationEpoch,
            sessionID: calibrationSessionID
        )
    }

    public func stop() async {
        guard !stopping else {
            _ = await lifecycleTask?.result
            return
        }
        stopping = true
        let lifecycleTask = lifecycleTask
        lifecycleTask?.cancel()
        connectionRunner?.cancel()
        controlContinuation?.finish()
        client?.beginGracefulShutdown()
        await stopStreamingIfNeeded(countDiscardedAsDrops: true)
        _ = await lifecycleTask?.result
        self.lifecycleTask = nil
        connectionRunner = nil
        videoTasks.removeAll()
        poseTask = nil
        imuTask = nil
        depthTask = nil
        confidenceTask = nil
        client = nil
    }

    public func snapshot() -> NodeRuntimeSnapshot {
        makeSnapshot()
    }

    public nonisolated func updateHealth(
        thermalState: NodeThermalState,
        batteryLevel: Float
    ) {
        health.withLock {
            $0.thermalState = thermalState
            $0.batteryLevel = (0...1).contains(batteryLevel) ? batteryLevel : -1
        }
    }

    /// Accepts a captured access unit synchronously; capture never waits on I/O.
    public nonisolated func submitVideoSample(
        streamID: String,
        sourceTimestampNs: Int64,
        keyframe: Bool,
        codecConfigId: UInt32,
        payload: Data
    ) {
        guard captureSubmissionBarrier.begin() else { return }
        defer { captureSubmissionBarrier.end() }
        let accepted = captureState.withLock { state -> (
            String, String, UInt64, UInt64, UInt64,
            BoundedSampleQueue<IphoneRerun_V1_VideoSample>
        )? in
            guard state.active, let videoState = state.videoStates[streamID] else { return nil }
            let sequence = videoState.nextSequence
            let captureID = state.nextCaptureID
            state.videoStates[streamID]!.nextSequence += 1
            state.nextCaptureID += 1
            return (state.nodeID, state.sessionID, state.epoch, sequence, captureID, videoState.queue)
        }
        guard let accepted else { return }
        var identity = IphoneRerun_V1_SampleIdentity()
        identity.nodeID = accepted.0
        identity.streamID = streamID
        identity.sessionID = accepted.1
        identity.streamEpoch = accepted.2
        identity.sequence = accepted.3
        identity.captureID = accepted.4
        identity.sourceTimestampNs = sourceTimestampNs
        identity.clockDomainID = NodeClock.clockDomainID

        var sample = IphoneRerun_V1_VideoSample()
        sample.identity = identity
        sample.keyframe = keyframe
        sample.codecConfigID = codecConfigId
        sample.payload = payload
        if let data = try? sample.serializedData() {
            recorderIngress?.submit(RecordedSample(
                streamID: streamID, protoName: IphoneRerun_V1_VideoSample.protoMessageName,
                sessionID: accepted.1, epoch: accepted.2, sequence: accepted.3,
                isVideo: true, keyframe: keyframe, data: data,
                ingestTimeNs: UInt64(max(0, NodeClock.nowNanoseconds()))
            ))
        }
        accepted.5.enqueue(sample)
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    /// Accepts one CoreMotion accelerometer/gyroscope reading without awaiting I/O.
    public nonisolated func submitImuSample(
        sourceTimestampNs: Int64,
        accel: (x: Double, y: Double, z: Double),
        gyro: (x: Double, y: Double, z: Double)
    ) {
        captureState.withLock { state in
            guard state.active, state.imuEnabled else { return }
            let sequence = state.nextImuSequence
            let captureID = state.nextImuCaptureID
            state.nextImuSequence += 1
            state.nextImuCaptureID += 1
            var sample = IphoneRerun_V1_ImuSample()
            sample.identity = Self.sampleIdentity(
                state: state,
                streamID: Self.imuStreamID,
                sequence: sequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs
            )
            sample.accelX = accel.x
            sample.accelY = accel.y
            sample.accelZ = accel.z
            sample.gyroX = gyro.x
            sample.gyroY = gyro.y
            sample.gyroZ = gyro.z
            if let data = try? sample.serializedData() {
                self.recorderIngress?.submit(RecordedSample(
                    streamID: Self.imuStreamID, protoName: IphoneRerun_V1_ImuSample.protoMessageName,
                    sessionID: state.sessionID, epoch: state.epoch, sequence: sequence,
                    data: data, ingestTimeNs: UInt64(max(0, NodeClock.nowNanoseconds()))
                ))
            }
            state.imuQueue?.enqueue(sample)
        }
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    /// Enqueues one orientation-only CoreMotion attitude on the pose RPC.
    public nonisolated func submitMotionPose(
        sourceTimestampNs: Int64,
        attitude: IphoneRerun_V1_CameraPose
    ) {
        captureState.withLock { state in
            guard state.active, state.poseEnabled,
                  activePoseStreamID == NodeRuntimeStream.poseMotion
            else { return }
            let sequence = state.nextPoseSequence
            let captureID = state.nextPoseCaptureID
            state.nextPoseSequence += 1
            state.nextPoseCaptureID += 1
            var sample = IphoneRerun_V1_PoseSample()
            sample.identity = Self.sampleIdentity(
                state: state,
                streamID: activePoseStreamID,
                sequence: sequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs
            )
            sample.pose = attitude
            if let data = try? sample.serializedData() {
                self.submitRecorded(
                    sample.identity,
                    protoName: IphoneRerun_V1_PoseSample.protoMessageName,
                    data: data
                )
            }
            state.poseQueue?.enqueue(sample)
        }
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    /// Enqueues one independently delivered AVFoundation LiDAR depth frame.
    public nonisolated func submitDepthSample(
        sourceTimestampNs: Int64,
        packed: PackedDepthBuffer
    ) {
        guard captureSubmissionBarrier.begin() else { return }
        defer { captureSubmissionBarrier.end() }
        captureState.withLock { state in
            guard state.active, state.depthEnabled, let depthQueue = state.depthQueue else { return }
            let sequence = state.nextDepthSequence
            let captureID = state.nextCaptureID
            state.nextDepthSequence += 1
            state.nextCaptureID += 1
            var sample = IphoneRerun_V1_DepthSample()
            sample.identity = Self.sampleIdentity(
                state: state,
                streamID: activeDepthStreamID,
                sequence: sequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs
            )
            sample.width = UInt32(packed.width)
            sample.height = UInt32(packed.height)
            sample.rowStrideBytes = UInt32(packed.rowStrideBytes)
            sample.encoding = .uint16MillimetersLe
            sample.unitScale = 0.001
            sample.invalidValue = 0
            sample.data = packed.data
            if let data = try? sample.serializedData() {
                self.submitRecorded(
                    sample.identity,
                    protoName: IphoneRerun_V1_DepthSample.protoMessageName,
                    data: data
                )
            }
            depthQueue.enqueue(sample)
        }
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    /// Enqueues video and pose from one ARFrame with one shared capture id.
    /// Each logical stream advances and drops independently.
    public nonisolated func submitArkitFrame(
        sourceTimestampNs: Int64,
        keyframe: Bool,
        codecConfigId: UInt32,
        payload: Data,
        pose: IphoneRerun_V1_CameraPose,
        intrinsics: IphoneRerun_V1_CameraIntrinsics,
        depth: ArkitDepthFrame? = nil
    ) {
        captureState.withLock { state in
            guard state.active, let videoState = state.videoStates[primaryVideoStreamID] else { return }
            let captureID = state.nextCaptureID
            let videoSequence = videoState.nextSequence
            let poseSequence = state.nextPoseSequence
            state.nextCaptureID += 1
            state.videoStates[primaryVideoStreamID]!.nextSequence += 1
            state.nextPoseSequence += 1

            let videoIdentity = Self.sampleIdentity(
                state: state,
                streamID: primaryVideoStreamID,
                sequence: videoSequence,
                captureID: captureID,
                sourceTimestampNs: sourceTimestampNs
            )
            var video = IphoneRerun_V1_VideoSample()
            video.identity = videoIdentity
            video.keyframe = keyframe
            video.codecConfigID = codecConfigId
            video.payload = payload

            var poseIdentity = videoIdentity
            poseIdentity.streamID = activePoseStreamID
            poseIdentity.sequence = poseSequence
            var poseSample = IphoneRerun_V1_PoseSample()
            poseSample.identity = poseIdentity
            poseSample.pose = pose
            poseSample.intrinsics = intrinsics

            if state.depthEnabled, let depth, let depthQueue = state.depthQueue {
                var depthSample = IphoneRerun_V1_DepthSample()
                depthSample.identity = Self.sampleIdentity(
                    state: state,
                    streamID: activeDepthStreamID,
                    sequence: state.nextDepthSequence,
                    captureID: captureID,
                    sourceTimestampNs: sourceTimestampNs
                )
                state.nextDepthSequence += 1
                depthSample.width = depth.width
                depthSample.height = depth.height
                depthSample.rowStrideBytes = depth.width * 2
                depthSample.encoding = .uint16MillimetersLe
                depthSample.unitScale = 0.001
                depthSample.invalidValue = 0
                depthSample.data = depth.depthMillimetersLE
                if let data = try? depthSample.serializedData() {
                    self.submitRecorded(depthSample.identity, protoName: IphoneRerun_V1_DepthSample.protoMessageName,
                                        data: data)
                }
                depthQueue.enqueue(depthSample)

                if state.confidenceEnabled, let confidence = depth.confidence,
                   let confidenceQueue = state.confidenceQueue {
                    var confidenceSample = IphoneRerun_V1_ConfidenceSample()
                    confidenceSample.identity = Self.sampleIdentity(
                        state: state,
                        streamID: Self.confidenceStreamID,
                        sequence: state.nextConfidenceSequence,
                        captureID: captureID,
                        sourceTimestampNs: sourceTimestampNs
                    )
                    state.nextConfidenceSequence += 1
                    confidenceSample.width = depth.width
                    confidenceSample.height = depth.height
                    confidenceSample.rowStrideBytes = depth.width
                    confidenceSample.data = confidence
                    if let data = try? confidenceSample.serializedData() {
                        self.submitRecorded(confidenceSample.identity,
                                            protoName: IphoneRerun_V1_ConfidenceSample.protoMessageName, data: data)
                    }
                    confidenceQueue.enqueue(confidenceSample)
                }
            }

            if let data = try? video.serializedData() {
                self.submitRecorded(video.identity, protoName: IphoneRerun_V1_VideoSample.protoMessageName,
                                    data: data, isVideo: true, keyframe: keyframe)
            }
            if let data = try? poseSample.serializedData() {
                self.submitRecorded(poseSample.identity, protoName: IphoneRerun_V1_PoseSample.protoMessageName,
                                    data: data)
            }
            videoState.queue.enqueue(video)
            state.poseQueue?.enqueue(poseSample)
        }
        metrics.withLock { $0.lastLiveSubmitNs = NodeClock.nowNanoseconds() }
    }

    private nonisolated func submitRecorded(
        _ identity: IphoneRerun_V1_SampleIdentity, protoName: String, data: Data,
        isVideo: Bool = false, keyframe: Bool = false
    ) {
        recorderIngress?.submit(RecordedSample(
            streamID: identity.streamID, protoName: protoName, sessionID: identity.sessionID,
            epoch: identity.streamEpoch, sequence: identity.sequence, isVideo: isVideo,
            keyframe: keyframe, data: data,
            ingestTimeNs: UInt64(max(0, NodeClock.nowNanoseconds()))
        ))
    }

    private nonisolated static func sampleIdentity(
        state: borrowing CaptureState,
        streamID: String,
        sequence: UInt64,
        captureID: UInt64,
        sourceTimestampNs: Int64
    ) -> IphoneRerun_V1_SampleIdentity {
        var identity = IphoneRerun_V1_SampleIdentity()
        identity.nodeID = state.nodeID
        identity.streamID = streamID
        identity.sessionID = state.sessionID
        identity.streamEpoch = state.epoch
        identity.sequence = sequence
        identity.captureID = captureID
        identity.sourceTimestampNs = sourceTimestampNs
        identity.clockDomainID = NodeClock.clockDomainID
        return identity
    }

    private func connectionLoop() async {
        var firstAttempt = true
        while !stopping && !Task.isCancelled {
            if firstAttempt {
                firstAttempt = false
                transition(to: .connecting)
            }
            do {
                let transport = try await transportFactory()
                let client = GRPCClient(transport: transport)
                self.client = client
                let runner = Task { try await client.runConnections() }
                connectionRunner = runner
                do {
                    try await runControlSession(client: client)
                    if !stopping { throw NodeRuntimeError.connectionEnded }
                } catch {
                    if stopping || Task.isCancelled {
                        client.beginGracefulShutdown()
                        runner.cancel()
                        _ = await runner.result
                        return
                    }
                    await disconnected(error)
                    client.beginGracefulShutdown()
                    _ = await runner.result
                    connectionRunner = nil
                    let versionMismatch = String(describing: error).contains("protocol version mismatch")
                    let delay = versionMismatch ? slowRetryDelay : backoff.nextDelay()
                    if versionMismatch {
                        transition(to: .error(String(describing: error)))
                    } else {
                        transition(to: .reconnecting(delay: delay))
                    }
                    try await Task.sleep(for: .seconds(delay))
                }
            } catch is CancellationError {
                return
            } catch {
                if stopping { return }
                await disconnected(error)
                let delay = backoff.nextDelay()
                transition(to: .reconnecting(delay: delay))
                try? await Task.sleep(for: .seconds(delay))
            }
        }
    }

    private func runControlSession(client: GRPCClient<Transport>) async throws {
        welcomed = false
        let pair = AsyncStream<IphoneRerun_V1_NodeMessage>.makeStream()
        controlContinuation = pair.continuation
        var hello = IphoneRerun_V1_NodeHello()
        hello.protocolVersion = .protocolVersion5
        hello.nodeID = identity.nodeID
        hello.model = identity.model
        hello.camera = identity.camera
        hello.capabilities = capabilities.protobuf
        hello.recording = await recorder?.state().protobuf ?? IphoneRerun_V1_RecordingState()
        var helloMessage = IphoneRerun_V1_NodeMessage()
        helloMessage.hello = hello
        pair.continuation.yield(helloMessage)

        // Counter-bearing UI snapshots ride the same cadence: per-sample
        // callbacks would spawn a Task and take several locks 60x/sec for
        // data the UI reads coarsely. State *transitions* still publish
        // immediately via transition(to:).
        let statusTask = Task {
            while !Task.isCancelled {
                try? await Task.sleep(for: statusInterval)
                if !Task.isCancelled {
                    await self.emitStatus()
                    self.publishSnapshot()
                }
            }
        }
        defer {
            statusTask.cancel()
            pair.continuation.finish()
            controlContinuation = nil
        }

        let coordinator = IphoneRerun_V1_CoordinatorService.Client(wrapping: client)
        try await coordinator.control { writer in
            for await message in pair.stream {
                try await writer.write(message)
            }
        } onResponse: { response in
            for try await message in response.messages {
                try await self.handleCoordinatorMessage(message, client: client)
            }
        }
    }

    private func handleCoordinatorMessage(
        _ message: IphoneRerun_V1_CoordinatorMessage,
        client: GRPCClient<Transport>
    ) async throws {
        switch message.msg {
        case .welcome(let welcome):
            guard !welcomed else { return }
            guard welcome.protocolVersion == .protocolVersion5 else {
                throw NodeRuntimeError.versionMismatch(
                    "protocol version mismatch: node=4 coordinator=\(welcome.protocolVersion.rawValue)"
                )
            }
            welcomed = true
            sessionID = welcome.sessionID
            backoff.reset()
            metrics.withLock { $0.lastError = "" }
            transition(to: .ready)
            startTransfer(client: client)
        case .command(let command):
            guard welcomed else { throw NodeRuntimeError.expectedWelcome }
            await apply(command: command, client: client)
        case .configure(let configure):
            guard welcomed else { throw NodeRuntimeError.expectedWelcome }
            await apply(configure: configure)
        case nil:
            break
        }
    }

    private func apply(configure: IphoneRerun_V1_Configure) async {
        let previous = appliedConfiguration
        var updated = previous
        for request in configure.request.streams {
            guard let index = updated.streams.firstIndex(where: { $0.streamID == request.streamID }) else {
                continue
            }
            let capability = capabilities.capability(for: request.streamID)
            updated.streams[index].supported = capability?.supported ?? false
            updated.streams[index].detail = capability?.detail ?? "unknown stream"
            let isRequiredCaptureStream = videoStreamIDs.contains(request.streamID)
                || request.streamID == activePoseStreamID
            updated.streams[index].enabled = (isRequiredCaptureStream || request.enabled)
                && (capability?.supported ?? false)
            if isRequiredCaptureStream, capability?.supported == true {
                updated.streams[index].detail = "required capture stream; not runtime configurable"
            }
        }
        if updated.streams.first(where: { $0.streamID == activeDepthStreamID })?.enabled != true,
           let confidence = updated.streams.firstIndex(where: { $0.streamID == Self.confidenceStreamID }) {
            updated.streams[confidence].enabled = false
            if updated.streams[confidence].supported {
                updated.streams[confidence].detail = "requires depth/arkit to be enabled"
            }
        }
        let changed = updated != appliedConfiguration
        captureState.withLock { state in
            state.imuEnabled = updated.streams.first {
                $0.streamID == Self.imuStreamID
            }?.enabled == true
            state.depthEnabled = updated.streams.first {
                $0.streamID == activeDepthStreamID
            }?.enabled == true
            state.confidenceEnabled = state.depthEnabled && updated.streams.first {
                $0.streamID == Self.confidenceStreamID
            }?.enabled == true
        }
        if changed { await reconfigureOptionalSenders(from: previous, to: updated) }
        appliedConfiguration = updated
        if changed { await callbacks.onConfigurationChange(updated) }

        var ack = IphoneRerun_V1_ConfigureAck()
        ack.commandID = configure.commandID
        ack.applied = updated
        var message = IphoneRerun_V1_NodeMessage()
        message.configureAck = ack
        controlContinuation?.yield(message)
    }

    private func reconfigureOptionalSenders(
        from previous: IphoneRerun_V1_AppliedConfiguration,
        to updated: IphoneRerun_V1_AppliedConfiguration
    ) async {
        guard streaming, let client else { return }
        func enabled(_ streamID: String, in configuration: IphoneRerun_V1_AppliedConfiguration) -> Bool {
            configuration.streams.first { $0.streamID == streamID }?.enabled == true
        }

        if !enabled(Self.imuStreamID, in: previous), enabled(Self.imuStreamID, in: updated),
           let queue = captureState.withLock({ $0.imuQueue }) {
            startImuSender(client: client, queue: queue)
        }
        if !enabled(activeDepthStreamID, in: previous), enabled(activeDepthStreamID, in: updated),
           let queue = captureState.withLock({ $0.depthQueue }) {
            startDepthSender(client: client, queue: queue)
        }
        if !enabled(Self.confidenceStreamID, in: previous), enabled(Self.confidenceStreamID, in: updated),
           let queue = captureState.withLock({ $0.confidenceQueue }) {
            startConfidenceSender(client: client, queue: queue)
        }

        if enabled(Self.confidenceStreamID, in: previous), !enabled(Self.confidenceStreamID, in: updated) {
            let task = confidenceTask
            confidenceTask = nil
            let old = captureState.withLock { state in
                let old = state.confidenceQueue
                state.confidenceQueue = BoundedSampleQueue(capacity: poseCapacity)
                return old
            }
            await teardownOptionalSender(queue: old, task: task) { drops in
                self.metrics.withLock { $0.confidenceDiscardedDrops += drops }
            }
        }
        if enabled(activeDepthStreamID, in: previous), !enabled(activeDepthStreamID, in: updated) {
            let task = depthTask
            depthTask = nil
            let old = captureState.withLock { state in
                let old = state.depthQueue
                state.depthQueue = BoundedSampleQueue(capacity: poseCapacity)
                return old
            }
            await teardownOptionalSender(queue: old, task: task) { drops in
                self.metrics.withLock { $0.depthDiscardedDrops += drops }
            }
        }
        if enabled(Self.imuStreamID, in: previous), !enabled(Self.imuStreamID, in: updated) {
            let task = imuTask
            imuTask = nil
            let old = captureState.withLock { state in
                let old = state.imuQueue
                state.imuQueue = BoundedSampleQueue(capacity: imuCapacity)
                return old
            }
            await teardownOptionalSender(queue: old, task: task) { drops in
                self.metrics.withLock { $0.imuDiscardedDrops += drops }
            }
        }
    }

    private func teardownOptionalSender<Sample: Sendable>(
        queue: BoundedSampleQueue<Sample>?,
        task: Task<Void, Never>?,
        recordDiscarded: (UInt64) -> Void
    ) async {
        let queuedDrops = queue?.dropCount ?? 0
        let discarded = UInt64(queue?.discardAll() ?? 0)
        recordDiscarded(queuedDrops + discarded)
        let teardown = makeSenderTeardown(queue: queue, task: task)
        teardown.finish()
        teardown.cancel()
        await teardown.waitForResult()
    }

    private func makeSenderTeardown<Sample: Sendable>(
        queue: BoundedSampleQueue<Sample>?,
        task: Task<Void, Never>?
    ) -> SenderTeardown {
        SenderTeardown(
            finish: { queue?.finish() },
            cancel: { task?.cancel() },
            waitForResult: { await waitForSenderResult(task) }
        )
    }

    private func apply(command: IphoneRerun_V1_Command, client: GRPCClient<Transport>) async {
        switch command.type {
        case .start:
            let hadRecorder = recorder != nil
            await startRecorderIfNeeded()
            if recordingStorageRoot != nil, recorder == nil {
                let detail = metrics.withLock { $0.lastError }
                transition(to: .ready)
                sendAck(
                    commandID: command.commandID, state: .ready,
                    error: detail.isEmpty ? "recorder failed to start" : detail
                )
                return
            }
            // The welcome-time transfer kick is a no-op on a fresh launch
            // (no recorder yet), so segments pending from a previous run
            // start uploading here, once the resumed recorder exists.
            if !hadRecorder, recorder != nil { startTransfer(client: client) }
            if !streaming {
                let captureAlreadyActive = captureState.withLock { $0.active }
                epoch = epochStore.next()
                let videoStates = Dictionary(uniqueKeysWithValues: videoStreamIDs.map { streamID in
                    (streamID, VideoStreamState(
                        queue: BoundedSampleQueue<IphoneRerun_V1_VideoSample>(capacity: videoCapacity)
                    ))
                })
                let poseQueue = BoundedSampleQueue<IphoneRerun_V1_PoseSample>(capacity: poseCapacity)
                let imuQueue = BoundedSampleQueue<IphoneRerun_V1_ImuSample>(capacity: imuCapacity)
                let depthQueue = BoundedSampleQueue<IphoneRerun_V1_DepthSample>(capacity: poseCapacity)
                let confidenceQueue = BoundedSampleQueue<IphoneRerun_V1_ConfidenceSample>(capacity: poseCapacity)
                metrics.withLock { metrics in
                    metrics.videoLastSequences = Dictionary(
                        uniqueKeysWithValues: videoStreamIDs.map { ($0, 0) }
                    )
                    metrics.lastCaptureToSendNs = 0
                    metrics.videoDiscardedDrops = Dictionary(
                        uniqueKeysWithValues: videoStreamIDs.map { ($0, 0) }
                    )
                    metrics.poseDiscardedDrops = 0
                    metrics.poseLastSequence = 0
                    metrics.imuDiscardedDrops = 0
                    metrics.imuLastSequence = 0
                    metrics.depthDiscardedDrops = 0
                    metrics.depthLastSequence = 0
                    metrics.confidenceDiscardedDrops = 0
                    metrics.confidenceLastSequence = 0
                    metrics.epochStartedNs = NodeClock.nowNanoseconds()
                }
                captureSubmissionBarrier.activate()
                captureState.withLock { state in
                    state.active = true
                    state.poseEnabled = isStreamEnabled(activePoseStreamID)
                    state.imuEnabled = isStreamEnabled(Self.imuStreamID)
                    state.depthEnabled = isStreamEnabled(activeDepthStreamID)
                    state.confidenceEnabled = state.depthEnabled
                        && isStreamEnabled(Self.confidenceStreamID)
                    state.sessionID = sessionID
                    state.epoch = epoch
                    state.nextPoseSequence = 1
                    state.nextPoseCaptureID = 1
                    state.nextCaptureID = 1
                    state.nextImuSequence = 1
                    state.nextImuCaptureID = 1
                    state.nextDepthSequence = 1
                    state.nextConfidenceSequence = 1
                    state.videoStates = videoStates
                    state.poseQueue = poseQueue
                    state.imuQueue = imuQueue
                    state.depthQueue = depthQueue
                    state.confidenceQueue = confidenceQueue
                }
                captureGeneration &+= 1
                let startGeneration = captureGeneration
                let startTask: Task<Void, Error>? = if captureAlreadyActive {
                    nil
                } else {
                    Task { try await callbacks.onStartCapture() }
                }
                captureStartTask = startTask
                do {
                    if let startTask { try await startTask.value }
                } catch {
                    if captureGeneration != startGeneration || stopping { return }
                    captureStartTask = nil
                    captureSubmissionBarrier.stopAndWait()
                    captureState.withLock { state in
                        state.active = false
                        state.videoStates.removeAll()
                        state.poseQueue = nil
                        state.imuQueue = nil
                        state.depthQueue = nil
                        state.confidenceQueue = nil
                    }
                    videoStates.values.forEach { $0.queue.finish() }
                    poseQueue.finish()
                    imuQueue.finish()
                    depthQueue.finish()
                    confidenceQueue.finish()
                    let message = String(describing: error)
                    metrics.withLock { $0.lastError = message }
                    await recorderIngress?.close()
                    await recorder?.finish()
                    recorder = nil
                    recorderIngress = nil
                    recordingDefaults?.removeObject(forKey: recordingDefaultsKey)
                    transition(to: .ready)
                    sendAck(commandID: command.commandID, state: .ready, error: message)
                    return
                }
                guard captureGeneration == startGeneration, !stopping,
                      captureState.withLock({ $0.active }) else { return }
                captureStartTask = nil
                streaming = true
                for streamID in videoStreamIDs {
                    if let queue = videoStates[streamID]?.queue {
                        startVideoSender(client: client, streamID: streamID, queue: queue)
                    }
                }
                if isStreamEnabled(activePoseStreamID) {
                    startPoseSender(client: client, queue: poseQueue)
                }
                if isStreamEnabled(Self.imuStreamID) {
                    startImuSender(client: client, queue: imuQueue)
                }
                if isStreamEnabled(activeDepthStreamID) {
                    startDepthSender(client: client, queue: depthQueue)
                    if isStreamEnabled(Self.confidenceStreamID) {
                        startConfidenceSender(client: client, queue: confidenceQueue)
                    }
                }
                transition(to: .streaming)
            }
            sendAck(commandID: command.commandID, state: .streaming)
            // Report after EVERY streaming ack, not just a fresh epoch: an
            // idempotent START (e.g. issued by a coordinator that restarted
            // mid-capture) reaches a session that has never seen the rig.
            // The coordinator dedupes identical epoch-scoped reports.
            startCalibrationReporting()
        case .stop:
            await stopStreamingIfNeeded(countDiscardedAsDrops: true)
            await recorderIngress?.close()
            await recorder?.finish()
            let activeTransfer = transferTask
            activeTransfer?.cancel()
            _ = await activeTransfer?.result
            transferTask = nil
            let finalManifest: RecordingManifest? = if let recorder {
                await recorder.currentManifest()
            } else {
                nil
            }
            if let recorder { try? await transfer(recorder: recorder, client: client) }
            recorder = nil
            recorderIngress = nil
            if finalManifest?.complete == true {
                recordingDefaults?.removeObject(forKey: recordingDefaultsKey)
            }
            transition(to: .ready)
            sendAck(commandID: command.commandID, state: .ready)
        case .unspecified, .UNRECOGNIZED:
            sendAck(commandID: command.commandID, state: streaming ? .streaming : .ready, error: "unsupported command")
        }
    }

    private func startPoseSender(
        client: GRPCClient<Transport>,
        queue: BoundedSampleQueue<IphoneRerun_V1_PoseSample>
    ) {
        poseTask?.cancel()
        poseTask = startSender(
            client: client,
            queue: queue,
            stream: { coordinator, producer in
                _ = try await coordinator.streamPoses(requestProducer: producer)
            },
            prepareSample: { sample in
                self.metrics.withLock { $0.poseLastSequence = sample.identity.sequence }
                return (sample, {})
            }
        )
    }

    private func startVideoSender(
        client: GRPCClient<Transport>,
        streamID: String,
        queue: BoundedSampleQueue<IphoneRerun_V1_VideoSample>
    ) {
        videoTasks[streamID]?.cancel()
        videoTasks[streamID] = startSender(
            client: client,
            queue: queue,
            stream: { coordinator, producer in
                _ = try await coordinator.streamVideo(requestProducer: producer)
            },
            prepareSample: { queued in
                var sample = queued
                let now = NodeClock.nowNanoseconds()
                sample.sendTimestampNs = max(now, sample.identity.sourceTimestampNs)
                let latency = max(0, sample.sendTimestampNs - sample.identity.sourceTimestampNs)
                self.metrics.withLock { metrics in
                    metrics.videoLastSequences[streamID] = sample.identity.sequence
                    metrics.lastCaptureToSendNs = latency
                }
                return (sample, { self.metrics.withLock { $0.samplesSent += 1 } })
            }
        )
    }

    private func startCalibrationReporting() {
        calibrationTask?.cancel()
        let calibrationEpoch = epoch
        let calibrationSessionID = sessionID
        calibrationTask = Task {
            while !Task.isCancelled {
                let cameras = await callbacks.onProvideCalibration()
                guard !Task.isCancelled else { return }
                if !cameras.isEmpty {
                    self.sendCalibration(
                        cameras,
                        epoch: calibrationEpoch,
                        sessionID: calibrationSessionID
                    )
                    return
                }
                do {
                    try await Task.sleep(for: .milliseconds(250))
                } catch {
                    return
                }
            }
        }
    }

    private func sendCalibration(
        _ cameras: [IphoneRerun_V1_CameraCalibration],
        epoch calibrationEpoch: UInt64,
        sessionID calibrationSessionID: String
    ) {
        guard streaming, epoch == calibrationEpoch else { return }

        var report = IphoneRerun_V1_CalibrationReport()
        report.nodeID = identity.nodeID
        report.sessionID = calibrationSessionID
        report.streamEpoch = calibrationEpoch
        report.cameras = cameras
        var message = IphoneRerun_V1_NodeMessage()
        message.calibration = report
        controlContinuation?.yield(message)

        for camera in cameras {
            guard camera.streamID.hasPrefix(NodeRuntimeStream.videoPrefix)
                    || camera.streamID.hasPrefix(NodeRuntimeStream.depthPrefix)
            else { continue }
            var recordedReport = report
            recordedReport.cameras = [camera]
            guard let data = try? recordedReport.serializedData() else { continue }
            recorderIngress?.submit(RecordedSample(
                streamID: NodeRuntimeStream.calibrationStreamID(for: camera.streamID),
                protoName: IphoneRerun_V1_CalibrationReport.protoMessageName,
                sessionID: calibrationSessionID,
                epoch: calibrationEpoch,
                sequence: 1,
                data: data,
                ingestTimeNs: UInt64(max(0, NodeClock.nowNanoseconds()))
            ))
        }
    }

    private func startImuSender(
        client: GRPCClient<Transport>,
        queue: BoundedSampleQueue<IphoneRerun_V1_ImuSample>
    ) {
        imuTask?.cancel()
        imuTask = startSender(
            client: client,
            queue: queue,
            stream: { coordinator, producer in
                _ = try await coordinator.streamImu(requestProducer: producer)
            },
            prepareSample: { sample in
                self.metrics.withLock { $0.imuLastSequence = sample.identity.sequence }
                return (sample, {})
            }
        )
    }

    private func isStreamEnabled(_ streamID: String) -> Bool {
        appliedConfiguration.streams.first { $0.streamID == streamID }?.enabled == true
    }

    private func startDepthSender(
        client: GRPCClient<Transport>,
        queue: BoundedSampleQueue<IphoneRerun_V1_DepthSample>
    ) {
        depthTask?.cancel()
        depthTask = startSender(
            client: client,
            queue: queue,
            stream: { coordinator, producer in
                _ = try await coordinator.streamDepth(requestProducer: producer)
            },
            prepareSample: { sample in
                self.metrics.withLock { $0.depthLastSequence = sample.identity.sequence }
                return (sample, {})
            }
        )
    }

    private func startConfidenceSender(
        client: GRPCClient<Transport>,
        queue: BoundedSampleQueue<IphoneRerun_V1_ConfidenceSample>
    ) {
        confidenceTask?.cancel()
        confidenceTask = startSender(
            client: client,
            queue: queue,
            stream: { coordinator, producer in
                _ = try await coordinator.streamConfidence(requestProducer: producer)
            },
            prepareSample: { sample in
                self.metrics.withLock { $0.confidenceLastSequence = sample.identity.sequence }
                return (sample, {})
            }
        )
    }

    private func startSender<Sample: Sendable>(
        client: GRPCClient<Transport>,
        queue: BoundedSampleQueue<Sample>,
        stream: @escaping @Sendable (
            IphoneRerun_V1_CoordinatorService.Client<Transport>,
            @escaping @Sendable (RPCWriter<Sample>) async throws -> Void
        ) async throws -> Void,
        prepareSample: @escaping @Sendable (Sample) -> (Sample, @Sendable () -> Void)
    ) -> Task<Void, Never> {
        Task {
            let coordinator = IphoneRerun_V1_CoordinatorService.Client(wrapping: client)
            do {
                try await stream(coordinator) { writer in
                    while let queued = await queue.next() {
                        if Task.isCancelled { return }
                        let (sample, didWrite) = prepareSample(queued)
                        try await writer.write(sample)
                        didWrite()
                    }
                }
            } catch {
                if self.streaming && !self.stopping { self.senderFailed(error) }
            }
        }
    }

    private func senderFailed(_ error: Error) {
        metrics.withLock { $0.lastError = String(describing: error) }
        connectionRunner?.cancel()
    }

    private func stopStreamingIfNeeded(countDiscardedAsDrops: Bool) async {
        let captureActive = captureState.withLock { $0.active }
        guard streaming || captureStartTask != nil || captureActive else { return }
        captureGeneration &+= 1
        let startTask = captureStartTask
        captureStartTask = nil
        startTask?.cancel()
        _ = await startTask?.result
        let calibrationTask = calibrationTask
        self.calibrationTask = nil
        calibrationTask?.cancel()
        _ = await calibrationTask?.result
        streaming = false
        captureState.withLock { $0.active = false }
        captureSubmissionBarrier.stopAndWait()
        let videoTasks = videoTasks
        let poseTask = poseTask
        let imuTask = imuTask
        let depthTask = depthTask
        let confidenceTask = confidenceTask
        self.videoTasks.removeAll()
        self.poseTask = nil
        self.imuTask = nil
        self.depthTask = nil
        self.confidenceTask = nil
        let result = captureState.withLock { state -> (
            [String: (BoundedSampleQueue<IphoneRerun_V1_VideoSample>, Int)],
            BoundedSampleQueue<IphoneRerun_V1_PoseSample>?, Int,
            BoundedSampleQueue<IphoneRerun_V1_ImuSample>?, Int,
            BoundedSampleQueue<IphoneRerun_V1_DepthSample>?, Int,
            BoundedSampleQueue<IphoneRerun_V1_ConfidenceSample>?, Int
        ) in
            state.active = false
            let videoQueues = state.videoStates.mapValues { videoState in
                let queue = videoState.queue
                return (queue, Int(queue.dropCount) + queue.discardAll())
            }
            let poseQueue = state.poseQueue
            let imuQueue = state.imuQueue
            let depthQueue = state.depthQueue
            let confidenceQueue = state.confidenceQueue
            state.videoStates.removeAll()
            state.poseQueue = nil
            state.imuQueue = nil
            state.depthQueue = nil
            state.confidenceQueue = nil
            return (
                videoQueues,
                poseQueue, Int(poseQueue?.dropCount ?? 0) + (poseQueue?.discardAll() ?? 0),
                imuQueue, Int(imuQueue?.dropCount ?? 0) + (imuQueue?.discardAll() ?? 0),
                depthQueue, Int(depthQueue?.dropCount ?? 0) + (depthQueue?.discardAll() ?? 0),
                confidenceQueue, Int(confidenceQueue?.dropCount ?? 0)
                    + (confidenceQueue?.discardAll() ?? 0)
            )
        }
        if countDiscardedAsDrops {
            metrics.withLock {
                for (streamID, value) in result.0 {
                    $0.videoDiscardedDrops[streamID, default: 0] += UInt64(value.1)
                }
                $0.poseDiscardedDrops += UInt64(result.2)
                $0.imuDiscardedDrops += UInt64(result.4)
                $0.depthDiscardedDrops += UInt64(result.6)
                $0.confidenceDiscardedDrops += UInt64(result.8)
            }
        }
        var teardowns = result.0.map { streamID, value in
            makeSenderTeardown(queue: value.0, task: videoTasks[streamID])
        }
        teardowns.append(contentsOf: [
            makeSenderTeardown(queue: result.1, task: poseTask),
            makeSenderTeardown(queue: result.3, task: imuTask),
            makeSenderTeardown(queue: result.5, task: depthTask),
            makeSenderTeardown(queue: result.7, task: confidenceTask),
        ])
        for teardown in teardowns { teardown.finish() }
        for teardown in teardowns { teardown.cancel() }
        for teardown in teardowns { await teardown.waitForResult() }
        await callbacks.onStopCapture()
    }

    private func disconnected(_ error: Error) async {
        let activeTransfer = transferTask
        activeTransfer?.cancel()
        _ = await activeTransfer?.result
        transferTask = nil
        metrics.withLock { $0.lastError = String(describing: error) }
        if recorder != nil {
            await stopLiveSendersPreservingCapture()
        } else {
            await stopStreamingIfNeeded(countDiscardedAsDrops: true)
        }
        welcomed = false
        controlContinuation?.finish()
        controlContinuation = nil
    }

    private func sendAck(
        commandID: String,
        state: IphoneRerun_V1_NodeState,
        error: String = ""
    ) {
        var ack = IphoneRerun_V1_CommandAck()
        ack.commandID = commandID
        ack.appliedState = state
        ack.error = error
        var message = IphoneRerun_V1_NodeMessage()
        message.ack = ack
        controlContinuation?.yield(message)
    }

    private func emitStatus() async {
        guard welcomed else { return }
        let values = metrics.withLock { metrics in
            (
                metrics.videoLastSequences[primaryVideoStreamID] ?? 0,
                metrics.lastCaptureToSendNs,
                metrics.lastError
            )
        }
        var status = IphoneRerun_V1_NodeStatus()
        status.state = streaming ? .streaming : .ready
        status.streamEpoch = epoch
        status.lastSequence = values.0
        status.localDrops = currentDrops() + currentPoseDrops() + currentImuDrops()
            + currentDepthDrops() + currentConfidenceDrops()
        status.lastCaptureToSendNs = values.1
        status.lastError = values.2
        let deviceHealth = health.withLock { ($0.thermalState, $0.batteryLevel) }
        status.thermalState = deviceHealth.0.protobuf
        status.batteryLevel = deviceHealth.1
        status.appliedConfiguration = appliedConfiguration
        status.recording = await recorder?.state().protobuf ?? IphoneRerun_V1_RecordingState()
        status.streams = makeStreamTelemetry()
        var message = IphoneRerun_V1_NodeMessage()
        message.status = status
        controlContinuation?.yield(message)
    }

    private func transition(to newState: NodeRuntimeState) {
        state = newState
        callbacks.onStateChange(makeSnapshot())
    }

    private func publishSnapshot() {
        callbacks.onStateChange(makeSnapshot())
    }

    private func currentDrops() -> UInt64 {
        videoStreamIDs.reduce(0) { $0 + currentVideoDrops(streamID: $1) }
    }

    private func currentVideoDrops(streamID: String) -> UInt64 {
        let queueDrops = captureState.withLock { $0.videoStates[streamID]?.queue.dropCount ?? 0 }
        return metrics.withLock { $0.videoDiscardedDrops[streamID] ?? 0 } + queueDrops
    }

    private func currentPoseDrops() -> UInt64 {
        let queueDrops = captureState.withLock { $0.poseQueue?.dropCount ?? 0 }
        return metrics.withLock { $0.poseDiscardedDrops } + queueDrops
    }

    private func currentImuDrops() -> UInt64 {
        let queueDrops = captureState.withLock { $0.imuQueue?.dropCount ?? 0 }
        return metrics.withLock { $0.imuDiscardedDrops } + queueDrops
    }

    private func currentDepthDrops() -> UInt64 {
        let queueDrops = captureState.withLock { $0.depthQueue?.dropCount ?? 0 }
        return metrics.withLock { $0.depthDiscardedDrops } + queueDrops
    }

    private func currentConfidenceDrops() -> UInt64 {
        let queueDrops = captureState.withLock { $0.confidenceQueue?.dropCount ?? 0 }
        return metrics.withLock { $0.confidenceDiscardedDrops } + queueDrops
    }

    private func makeStreamTelemetry() -> [IphoneRerun_V1_StreamTelemetry] {
        guard streaming else { return [] }
        let metrics = metrics.withLock {
            (
                videos: $0.videoLastSequences,
                pose: $0.poseLastSequence,
                imu: $0.imuLastSequence,
                depth: $0.depthLastSequence,
                confidence: $0.confidenceLastSequence,
                started: $0.epochStartedNs
            )
        }
        let depths = captureState.withLock {
            var values = $0.videoStates.mapValues { $0.queue.count }
            values.merge([
                activePoseStreamID: $0.poseQueue?.count ?? 0,
                Self.imuStreamID: $0.imuQueue?.count ?? 0,
                activeDepthStreamID: $0.depthQueue?.count ?? 0,
                Self.confidenceStreamID: $0.confidenceQueue?.count ?? 0,
            ], uniquingKeysWith: { current, _ in current })
            return values
        }
        let elapsed = max(0, NodeClock.nowNanoseconds() - metrics.started)
        func make(_ streamID: String, _ sequence: UInt64, _ drops: UInt64) -> IphoneRerun_V1_StreamTelemetry {
            var telemetry = IphoneRerun_V1_StreamTelemetry()
            telemetry.streamID = streamID
            telemetry.streamEpoch = epoch
            telemetry.lastSequence = sequence
            telemetry.localDrops = drops
            telemetry.queueDepth = UInt64(depths[streamID] ?? 0)
            telemetry.rateHz = elapsed > 0
                ? Double(sequence) * 1_000_000_000 / Double(elapsed)
                : 0
            return telemetry
        }
        return appliedConfiguration.streams.compactMap { applied -> IphoneRerun_V1_StreamTelemetry? in
            guard applied.enabled else { return nil }
            switch applied.streamID {
            case let streamID where videoTasks[streamID] != nil:
                return make(streamID, metrics.videos[streamID] ?? 0, currentVideoDrops(streamID: streamID))
            case activePoseStreamID where poseTask != nil:
                return make(applied.streamID, metrics.pose, currentPoseDrops())
            case Self.imuStreamID where imuTask != nil:
                return make(applied.streamID, metrics.imu, currentImuDrops())
            case activeDepthStreamID where depthTask != nil:
                return make(applied.streamID, metrics.depth, currentDepthDrops())
            case Self.confidenceStreamID where confidenceTask != nil:
                return make(applied.streamID, metrics.confidence, currentConfidenceDrops())
            default: return nil
            }
        }
    }

    private func makeSnapshot() -> NodeRuntimeSnapshot {
        let values = metrics.withLock {
            ($0.samplesSent, $0.videoLastSequences[primaryVideoStreamID] ?? 0, $0.poseLastSequence)
        }
        return NodeRuntimeSnapshot(
            state: state,
            samplesSent: values.0,
            drops: currentDrops(),
            epoch: epoch,
            lastSequence: values.1,
            poseDrops: currentPoseDrops(),
            poseLastSequence: values.2
        )
    }

    private var recordingDefaultsKey: String { "StreamCore.activeRecording.\(identity.nodeID)" }

    private func startRecorderIfNeeded() async {
        guard recorder == nil, let root = recordingStorageRoot else { return }
        do {
            let id = recordingDefaults?.string(forKey: recordingDefaultsKey)
                ?? UUID().uuidString.lowercased()
            recordingDefaults?.set(id, forKey: recordingDefaultsKey)
            let value = try RecorderActor(
                storageRoot: root, recordingID: id, nodeID: identity.nodeID,
                appliedConfiguration: (try? appliedConfiguration.jsonString()) ?? "{}",
                capabilities: "{}", clockID: NodeClock.clockDomainID,
                configuration: RecorderConfiguration(requestKeyframe: callbacks.onRequestKeyframe)
            )
            try await value.start()
            recorder = value
            recorderIngress = RecorderIngress(recorder: value)
        } catch {
            metrics.withLock { $0.lastError = "recorder: \(error)" }
        }
    }

    private func stopLiveSendersPreservingCapture() async {
        guard streaming else { return }
        streaming = false
        let tasks = Array(videoTasks.values) + [poseTask, imuTask, depthTask, confidenceTask].compactMap { $0 }
        videoTasks.removeAll(); poseTask = nil; imuTask = nil; depthTask = nil; confidenceTask = nil
        let queues = captureState.withLock { state -> [AnyQueueFinish] in
            let values = state.videoStates.values.map { AnyQueueFinish($0.queue) } + [
                AnyQueueFinish(state.poseQueue),
                AnyQueueFinish(state.imuQueue), AnyQueueFinish(state.depthQueue),
                AnyQueueFinish(state.confidenceQueue),
            ]
            // Keep per-stream sequences alive while the recorder continues
            // through a transient control disconnect. Finished live queues
            // reject new enqueues until the reconnect starts a new epoch.
            state.poseQueue = nil; state.imuQueue = nil
            state.depthQueue = nil; state.confidenceQueue = nil
            return values
        }
        queues.forEach { $0.finish() }
        tasks.forEach { $0.cancel() }
        for task in tasks { await waitForSenderResult(task) }
    }

    private func startTransfer(client: GRPCClient<Transport>) {
        let previous = transferTask
        previous?.cancel()
        guard let recorder else { return }
        transferTask = Task {
            _ = await previous?.result
            try? await self.transfer(recorder: recorder, client: client)
        }
    }

    private func transfer(recorder: RecorderActor, client: GRPCClient<Transport>) async throws {
        let currentManifest = await recorder.currentManifest()
        let currentDirectory = await recorder.directory
        var recordings: [(RecordingManifest, URL)] = [(currentManifest, currentDirectory)]
        if let root = recordingStorageRoot,
           let directories = try? FileManager.default.contentsOfDirectory(
               at: root, includingPropertiesForKeys: [.isDirectoryKey]
           ) {
            for directory in directories.sorted(by: { $0.lastPathComponent < $1.lastPathComponent })
            where directory.standardizedFileURL != currentDirectory.standardizedFileURL {
                let manifestURL = directory.appendingPathComponent("manifest.json")
                guard let data = try? Data(contentsOf: manifestURL),
                      let manifest = try? JSONDecoder().decode(RecordingManifest.self, from: data)
                else { continue }
                recordings.append((manifest, directory))
            }
        }
        var firstError: (any Error)?
        for (manifest, recordingDirectory) in recordings {
            do {
                try await synchronize(
                    manifest: manifest, recordingDirectory: recordingDirectory, client: client
                )
            } catch {
                if firstError == nil { firstError = error }
            }
        }
        if let firstError { throw firstError }
    }

    private func synchronize(
        manifest: RecordingManifest,
        recordingDirectory: URL,
        client: GRPCClient<Transport>
    ) async throws {
        let segments: [TransferSegment] = manifest.segments.compactMap { segment in
            let state: IphoneRerun_V1_SegmentState
            let filename: String
            switch segment.state {
            case .sealed, .uploadPartial, .verified:
                state = .sealed
                filename = "\(segment.segmentID).mcap"
            case .recoveryNeeded where manifest.complete:
                state = .recoveryCandidate
                filename = "\(segment.segmentID).mcap.recovery"
            default:
                return nil
            }
            var descriptor = IphoneRerun_V1_SegmentDescriptor()
            descriptor.recordingID = manifest.recordingID
            descriptor.segmentID = segment.segmentID
            descriptor.index = segment.index
            descriptor.byteSize = segment.byteSize
            descriptor.sha256 = segment.sha256
            descriptor.state = state
            return TransferSegment(
                descriptor: descriptor,
                fileURL: recordingDirectory.appendingPathComponent(filename)
            )
        }
        guard !segments.isEmpty else { return }
        let agent = try TransferAgent(
            nodeID: identity.nodeID,
            stateURL: recordingDirectory.appendingPathComponent("transfer-state.json"),
            transport: GRPCTransferTransport(client: client),
            metrics: { [weak self] in self?.currentTransferMetrics() ?? LiveTransferMetrics() }
        )
        try await agent.synchronize(recordingID: manifest.recordingID, segments: segments)
    }

    private nonisolated func currentTransferMetrics() -> LiveTransferMetrics {
        let (active, depth) = captureState.withLock { state in
            (state.active, state.videoStates.values.reduce(0) { $0 + $1.queue.count })
        }
        // With capture stopped there is no live path to protect, and the
        // frozen last-submit timestamp would otherwise pause the stop-time
        // transfer forever.
        guard active else { return LiveTransferMetrics() }
        let last = metrics.withLock { $0.lastLiveSubmitNs }
        let age = last == 0 ? 0 : UInt64(max(0, NodeClock.nowNanoseconds() - last))
        return LiveTransferMetrics(oldestLiveAgeNs: age, videoQueueDepth: depth)
    }
}

private struct AnyQueueFinish: Sendable {
    let action: @Sendable () -> Void
    init<T: Sendable>(_ queue: BoundedSampleQueue<T>?) { action = { queue?.finish() } }
    func finish() { action() }
}

extension NodeRuntime where Transport == HTTP2ClientTransport.Posix {
    public init(
        target: NodeTarget,
        identity: NodeIdentity,
        capabilities: NodeCapabilities? = nil,
        videoCapacity: Int = NodeRuntime.defaultVideoCapacity,
        poseCapacity: Int = NodeRuntime.defaultPoseCapacity,
        epochStore: (any EpochStore)? = nil,
        callbacks: NodeRuntimeCallbacks = NodeRuntimeCallbacks()
    ) {
        self.init(
            identity: identity,
            capabilities: capabilities,
            videoCapacity: videoCapacity,
            poseCapacity: poseCapacity,
            epochStore: epochStore,
            callbacks: callbacks,
            recordingStorageRoot: FileManager.default.urls(
                for: .applicationSupportDirectory, in: .userDomainMask
            )[0].appendingPathComponent("recordings", isDirectory: true),
            recordingDefaults: .standard
        ) {
            try HTTP2ClientTransport.Posix(
                target: .dns(host: target.host, port: target.port),
                transportSecurity: .plaintext
            )
        }
    }
}

public typealias NetworkNodeRuntime = NodeRuntime<HTTP2ClientTransport.Posix>
