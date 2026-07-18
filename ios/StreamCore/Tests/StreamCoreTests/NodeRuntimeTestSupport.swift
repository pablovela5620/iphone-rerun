import Foundation
import GRPCCore
import GRPCInProcessTransport
import LocalRecorder
import SensorProto
import Synchronization
@testable import StreamCore

enum TestTimeout: Error {
    case timedOut(String)
}

enum TestCaptureError: Error {
    case startFailed
}

func makeSealedRecording(root: URL, recordingID: String) async throws {
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: recordingID, nodeID: "node-1", clockID: "clock"
    )
    try await recorder.start()
    await recorder.record(RecordedSample(
        streamID: "video/ultrawide",
        protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0",
        epoch: 1,
        sequence: 1,
        isVideo: true,
        keyframe: true,
        data: Data([1]),
        ingestTimeNs: 1
    ))
    await recorder.finish()
}

// The timeout only bounds the worst case — the loop returns as soon as the
// condition holds — so it is sized for loaded CI runners, not local runs.
func eventually(
    _ description: String,
    timeout: Duration = .seconds(10),
    condition: @escaping @Sendable () async -> Bool
) async throws {
    let clock = ContinuousClock()
    let deadline = clock.now.advanced(by: timeout)
    while clock.now < deadline {
        if await condition() { return }
        try await Task.sleep(for: .milliseconds(10))
    }
    throw TestTimeout.timedOut(description)
}

actor MockCoordinator: IphoneRerun_V1_CoordinatorService.SimpleServiceProtocol {
    let sessionID: String
    let protocolVersion: IphoneRerun_V1_ProtocolVersion
    let failVideoRPC: Bool
    let failPoseRPC: Bool
    let blockVideoRPC: Bool
    let blockDepthRPC: Bool
    private let commands: AsyncStream<IphoneRerun_V1_CoordinatorMessage>
    private let commandContinuation: AsyncStream<IphoneRerun_V1_CoordinatorMessage>.Continuation
    private var nodeMessages: [IphoneRerun_V1_NodeMessage] = []
    private var videoSamples: [IphoneRerun_V1_VideoSample] = []
    private var poseSamples: [IphoneRerun_V1_PoseSample] = []
    private var imuSamples: [IphoneRerun_V1_ImuSample] = []
    private var depthSamples: [IphoneRerun_V1_DepthSample] = []
    private var confidenceSamples: [IphoneRerun_V1_ConfidenceSample] = []
    private var helloCount = 0
    private var videoRPCStarts = 0
    private var videoRPCEnds = 0
    private var poseRPCStarts = 0
    private var poseRPCEnds = 0
    private var depthRPCStarts = 0

    init(
        sessionID: String = "session-1",
        protocolVersion: IphoneRerun_V1_ProtocolVersion = .protocolVersion6,
        failVideoRPC: Bool = false,
        failPoseRPC: Bool = false,
        blockVideoRPC: Bool = false,
        blockDepthRPC: Bool = false
    ) {
        self.sessionID = sessionID
        self.protocolVersion = protocolVersion
        self.failVideoRPC = failVideoRPC
        self.failPoseRPC = failPoseRPC
        self.blockVideoRPC = blockVideoRPC
        self.blockDepthRPC = blockDepthRPC
        let pair = AsyncStream<IphoneRerun_V1_CoordinatorMessage>.makeStream()
        self.commands = pair.stream
        self.commandContinuation = pair.continuation
    }

    nonisolated func send(_ type: IphoneRerun_V1_CommandType, id: String) {
        var command = IphoneRerun_V1_Command()
        command.type = type
        command.commandID = id
        var message = IphoneRerun_V1_CoordinatorMessage()
        message.command = command
        commandContinuation.yield(message)
    }

    nonisolated func configure(_ entries: [(String, Bool)], id: String) {
        var configure = IphoneRerun_V1_Configure()
        configure.commandID = id
        configure.request.streams = entries.map { streamID, enabled in
            var request = IphoneRerun_V1_StreamConfigRequest()
            request.streamID = streamID
            request.enabled = enabled
            return request
        }
        var message = IphoneRerun_V1_CoordinatorMessage()
        message.configure = configure
        commandContinuation.yield(message)
    }

    nonisolated func timePing(id: String, coordinatorSendNs: Int64) {
        var ping = IphoneRerun_V1_TimePing()
        ping.pingID = id
        ping.coordinatorSendNs = coordinatorSendNs
        var message = IphoneRerun_V1_CoordinatorMessage()
        message.timePing = ping
        commandContinuation.yield(message)
    }

    nonisolated func endControl() {
        commandContinuation.finish()
    }

    func messages() -> [IphoneRerun_V1_NodeMessage] { nodeMessages }
    func videos() -> [IphoneRerun_V1_VideoSample] { videoSamples }
    func videos(streamID: String) -> [IphoneRerun_V1_VideoSample] {
        videoSamples.filter { $0.identity.streamID == streamID }
    }
    func poses() -> [IphoneRerun_V1_PoseSample] { poseSamples }
    func imus() -> [IphoneRerun_V1_ImuSample] { imuSamples }
    func depths() -> [IphoneRerun_V1_DepthSample] { depthSamples }
    func confidences() -> [IphoneRerun_V1_ConfidenceSample] { confidenceSamples }
    func hellos() -> Int { helloCount }
    func videoRPCCounts() -> (starts: Int, ends: Int) { (videoRPCStarts, videoRPCEnds) }
    func poseRPCCounts() -> (starts: Int, ends: Int) { (poseRPCStarts, poseRPCEnds) }
    func depthRPCStartCount() -> Int { depthRPCStarts }

    func control(
        request: RPCAsyncSequence<IphoneRerun_V1_NodeMessage, any Error>,
        response: RPCWriter<IphoneRerun_V1_CoordinatorMessage>,
        context: ServerContext
    ) async throws {
        let reader = Task {
            for try await message in request {
                self.record(message)
            }
        }
        try await eventually("hello received") { await self.hellos() > 0 }

        guard protocolVersion == .protocolVersion6 else {
            reader.cancel()
            throw RPCError(code: .failedPrecondition, message: "protocol version mismatch")
        }
        var welcome = IphoneRerun_V1_Welcome()
        welcome.protocolVersion = protocolVersion
        welcome.sessionID = sessionID
        var message = IphoneRerun_V1_CoordinatorMessage()
        message.welcome = welcome
        try await response.write(message)
        for await command in commands {
            try await response.write(command)
        }
        reader.cancel()
    }

    func streamVideo(
        request: RPCAsyncSequence<IphoneRerun_V1_VideoSample, any Error>,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_VideoStreamSummary {
        videoRPCStarts += 1
        defer { videoRPCEnds += 1 }
        if failVideoRPC {
            throw RPCError(code: .unavailable, message: "video RPC failed")
        }
        if blockVideoRPC {
            try await Task.sleep(for: .seconds(1))
        }
        var count: UInt64 = 0
        for try await sample in request {
            videoSamples.append(sample)
            count += 1
        }
        var summary = IphoneRerun_V1_VideoStreamSummary()
        summary.receivedCount = count
        return summary
    }

    func streamPoses(
        request: RPCAsyncSequence<IphoneRerun_V1_PoseSample, any Error>,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_PoseStreamSummary {
        poseRPCStarts += 1
        defer { poseRPCEnds += 1 }
        if failPoseRPC {
            throw RPCError(code: .unavailable, message: "pose RPC failed")
        }
        var count: UInt64 = 0
        for try await sample in request {
            poseSamples.append(sample)
            count += 1
        }
        var summary = IphoneRerun_V1_PoseStreamSummary()
        summary.receivedCount = count
        return summary
    }

    func streamImu(
        request: RPCAsyncSequence<IphoneRerun_V1_ImuSample, any Error>,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_ImuStreamSummary {
        var summary = IphoneRerun_V1_ImuStreamSummary()
        for try await sample in request {
            imuSamples.append(sample)
            summary.receivedCount += 1
        }
        return summary
    }

    func streamDepth(
        request: RPCAsyncSequence<IphoneRerun_V1_DepthSample, any Error>,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_DepthStreamSummary {
        depthRPCStarts += 1
        if blockDepthRPC {
            try await Task.sleep(for: .seconds(10))
        }
        var summary = IphoneRerun_V1_DepthStreamSummary()
        for try await sample in request {
            depthSamples.append(sample)
            summary.receivedCount += 1
        }
        return summary
    }

    func streamConfidence(
        request: RPCAsyncSequence<IphoneRerun_V1_ConfidenceSample, any Error>,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_ConfidenceStreamSummary {
        var summary = IphoneRerun_V1_ConfidenceStreamSummary()
        for try await sample in request {
            confidenceSamples.append(sample)
            summary.receivedCount += 1
        }
        return summary
    }

    private func record(_ message: IphoneRerun_V1_NodeMessage) {
        nodeMessages.append(message)
        if case .hello? = message.msg { helloCount += 1 }
    }
}

func testIntrinsics() -> IphoneRerun_V1_CameraIntrinsics {
    var intrinsics = IphoneRerun_V1_CameraIntrinsics()
    intrinsics.fx = 1_500
    intrinsics.fy = 1_500
    intrinsics.cx = 960
    intrinsics.cy = 540
    intrinsics.width = 1_920
    intrinsics.height = 1_080
    return intrinsics
}

func testWorldPose() -> IphoneRerun_V1_WorldPose {
    var world = IphoneRerun_V1_WorldPose()
    world.translationX = 1
    world.translationY = 2
    world.translationZ = 3
    world.quaternionW = 1
    world.intrinsics = testIntrinsics()
    return world
}

func testCalibration(
    streamID: String,
    parentStreamID: String = ""
) -> IphoneRerun_V1_CameraCalibration {
    var calibration = IphoneRerun_V1_CameraCalibration()
    calibration.streamID = streamID
    calibration.intrinsics = testIntrinsics()
    calibration.parentStreamID = parentStreamID
    if !parentStreamID.isEmpty {
        var parentFromCamera = IphoneRerun_V1_Mat4()
        parentFromCamera.values = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, -0.014, 0, 0, 1]
        calibration.parentFromCamera = parentFromCamera
    }
    calibration.calibrationID = 1
    return calibration
}

final class CallbackCounts: Sendable {
    private struct Values: ~Copyable { var starts = 0; var stops = 0 }
    private let values = Mutex(Values())
    var starts: Int { values.withLock { $0.starts } }
    var stops: Int { values.withLock { $0.stops } }
    func started() { values.withLock { $0.starts += 1 } }
    func stopped() { values.withLock { $0.stops += 1 } }
}

final class StopOrderObservation: Sendable {
    private let senderEnded = Mutex(false)
    func record(senderEnded: Bool) { self.senderEnded.withLock { $0 = senderEnded } }
    var didObserveSenderEnd: Bool { senderEnded.withLock { $0 } }
}

final class BooleanObservation: Sendable {
    private let storage: Mutex<Bool>

    init(_ value: Bool) {
        self.storage = Mutex(value)
    }

    func withLock<Result>(
        _ body: (inout sending Bool) throws -> sending Result
    ) rethrows -> sending Result {
        try storage.withLock(body)
    }
}

final class StartAction: Sendable {
    private struct Storage: ~Copyable { var action: (@Sendable () -> Void)? }
    private let storage = Mutex(Storage())
    func set(_ action: @escaping @Sendable () -> Void) { storage.withLock { $0.action = action } }
    func call() { storage.withLock { $0.action }?() }
}

actor InProcessClientFactory {
    private var clients: [InProcessTransport.Client]
    init(_ clients: [InProcessTransport.Client]) { self.clients = clients }
    func next() throws -> InProcessTransport.Client {
        guard !clients.isEmpty else { throw TestTimeout.timedOut("no transport available") }
        return clients.removeFirst()
    }
}

func withRuntimeHarness(
    identity: NodeIdentity,
    capabilities: NodeCapabilities? = nil,
    videoCapacity: Int = NodeRuntime<InProcessTransport.Client>.defaultVideoCapacity,
    poseCapacity: Int = NodeRuntime<InProcessTransport.Client>.defaultPoseCapacity,
    imuCapacity: Int = NodeRuntime<InProcessTransport.Client>.defaultImuCapacity,
    statusInterval: Duration = .seconds(1),
    slowRetryDelay: Double = 30,
    backoff: sending BackoffSchedule = BackoffSchedule(),
    transferBackoff: sending BackoffSchedule = BackoffSchedule(base: 1, cap: 8),
    transferAttemptLimit: Int = 5,
    epochStore: any EpochStore = InMemoryEpochStore(),
    callbacks: NodeRuntimeCallbacks = NodeRuntimeCallbacks(),
    recordingStorageRoot: URL? = nil,
    recordingDefaults: sending UserDefaults? = nil,
    service: MockCoordinator = MockCoordinator(),
    additionalServices: [any RegistrableRPCService] = [],
    body: sending (MockCoordinator, NodeRuntime<InProcessTransport.Client>) async throws -> Void
) async throws {
    let transport = InProcessTransport()
    let server = GRPCServer(
        transport: transport.server,
        services: [service] + additionalServices
    )
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: identity,
        capabilities: capabilities,
        videoCapacity: videoCapacity,
        poseCapacity: poseCapacity,
        imuCapacity: imuCapacity,
        statusInterval: statusInterval,
        slowRetryDelay: slowRetryDelay,
        backoff: backoff,
        transferBackoff: transferBackoff,
        transferAttemptLimit: transferAttemptLimit,
        epochStore: epochStore,
        callbacks: callbacks,
        recordingStorageRoot: recordingStorageRoot,
        recordingDefaults: recordingDefaults,
        transportFactory: { transport.client }
    )

    let bodyResult: Result<Void, any Error>
    do {
        try await body(service, runtime)
        bodyResult = .success(())
    } catch {
        bodyResult = .failure(error)
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
    try bodyResult.get()
}
