import Foundation
import GRPCCore
import GRPCInProcessTransport
import SensorProto
import simd
import Synchronization
import Testing
@testable import StreamCore

private enum TestTimeout: Error {
    case timedOut(String)
}

private enum TestCaptureError: Error {
    case startFailed
}

private func eventually(
    _ description: String,
    timeout: Duration = .seconds(2),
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

private actor MockCoordinator: IphoneRerun_V1_CoordinatorService.SimpleServiceProtocol {
    let sessionID: String
    let protocolVersion: IphoneRerun_V1_ProtocolVersion
    let failVideoRPC: Bool
    let failPoseRPC: Bool
    private let commands: AsyncStream<IphoneRerun_V1_Command>
    private let commandContinuation: AsyncStream<IphoneRerun_V1_Command>.Continuation
    private var nodeMessages: [IphoneRerun_V1_NodeMessage] = []
    private var videoSamples: [IphoneRerun_V1_VideoSample] = []
    private var poseSamples: [IphoneRerun_V1_PoseSample] = []
    private var helloCount = 0
    private var videoRPCStarts = 0
    private var videoRPCEnds = 0
    private var poseRPCStarts = 0
    private var poseRPCEnds = 0

    init(
        sessionID: String = "session-1",
        protocolVersion: IphoneRerun_V1_ProtocolVersion = .protocolVersion2,
        failVideoRPC: Bool = false,
        failPoseRPC: Bool = false
    ) {
        self.sessionID = sessionID
        self.protocolVersion = protocolVersion
        self.failVideoRPC = failVideoRPC
        self.failPoseRPC = failPoseRPC
        let pair = AsyncStream<IphoneRerun_V1_Command>.makeStream()
        self.commands = pair.stream
        self.commandContinuation = pair.continuation
    }

    nonisolated func send(_ type: IphoneRerun_V1_CommandType, id: String) {
        var command = IphoneRerun_V1_Command()
        command.type = type
        command.commandID = id
        commandContinuation.yield(command)
    }

    nonisolated func endControl() {
        commandContinuation.finish()
    }

    func messages() -> [IphoneRerun_V1_NodeMessage] { nodeMessages }
    func videos() -> [IphoneRerun_V1_VideoSample] { videoSamples }
    func poses() -> [IphoneRerun_V1_PoseSample] { poseSamples }
    func hellos() -> Int { helloCount }
    func videoRPCCounts() -> (starts: Int, ends: Int) { (videoRPCStarts, videoRPCEnds) }
    func poseRPCCounts() -> (starts: Int, ends: Int) { (poseRPCStarts, poseRPCEnds) }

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

        guard protocolVersion == .protocolVersion2 else {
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
            var commandMessage = IphoneRerun_V1_CoordinatorMessage()
            commandMessage.command = command
            try await response.write(commandMessage)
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

    private func record(_ message: IphoneRerun_V1_NodeMessage) {
        nodeMessages.append(message)
        if case .hello? = message.msg { helloCount += 1 }
    }
}

private func testPose() -> IphoneRerun_V1_CameraPose {
    var pose = IphoneRerun_V1_CameraPose()
    pose.translationX = 1
    pose.translationY = 2
    pose.translationZ = 3
    pose.quaternionW = 1
    return pose
}

private func testIntrinsics() -> IphoneRerun_V1_CameraIntrinsics {
    var intrinsics = IphoneRerun_V1_CameraIntrinsics()
    intrinsics.fx = 1_500
    intrinsics.fy = 1_500
    intrinsics.cx = 960
    intrinsics.cy = 540
    intrinsics.width = 1_920
    intrinsics.height = 1_080
    return intrinsics
}

private final class CallbackCounts: Sendable {
    private struct Values: ~Copyable { var starts = 0; var stops = 0 }
    private let values = Mutex(Values())
    var starts: Int { values.withLock { $0.starts } }
    var stops: Int { values.withLock { $0.stops } }
    func started() { values.withLock { $0.starts += 1 } }
    func stopped() { values.withLock { $0.stops += 1 } }
}

private final class StopOrderObservation: Sendable {
    private let senderEnded = Mutex(false)
    func record(senderEnded: Bool) { self.senderEnded.withLock { $0 = senderEnded } }
    var didObserveSenderEnd: Bool { senderEnded.withLock { $0 } }
}

private final class StartAction: Sendable {
    private struct Storage: ~Copyable { var action: (@Sendable () -> Void)? }
    private let storage = Mutex(Storage())
    func set(_ action: @escaping @Sendable () -> Void) { storage.withLock { $0.action = action } }
    func call() { storage.withLock { $0.action }?() }
}

private actor InProcessClientFactory {
    private var clients: [InProcessTransport.Client]
    init(_ clients: [InProcessTransport.Client]) { self.clients = clients }
    func next() throws -> InProcessTransport.Client {
        guard !clients.isEmpty else { throw TestTimeout.timedOut("no transport available") }
        return clients.removeFirst()
    }
}

@Test func handshakeStartIsIdempotentAndStopIsIdempotent() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let counts = CallbackCounts()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        statusInterval: .milliseconds(50),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(
            onStartCapture: { counts.started() },
            onStopCapture: { counts.stopped() }
        ),
        transportFactory: { transport.client }
    )
    await runtime.start()

    try await eventually("runtime ready") { await runtime.snapshot().state == .ready }
    #expect(await service.hellos() == 1)
    let hello = await service.messages().compactMap { message -> IphoneRerun_V1_NodeHello? in
        if case .hello(let hello)? = message.msg { hello } else { nil }
    }.first
    #expect(hello?.protocolVersion == .protocolVersion2)
    #expect(hello?.nodeID == "node-1")

    service.send(.start, id: "start-1")
    try await eventually("first start ack") {
        await service.messages().contains { $0.ack.commandID == "start-1" && $0.ack.appliedState == .streaming }
    }
    service.send(.start, id: "start-2")
    try await eventually("second start ack") {
        await service.messages().contains { $0.ack.commandID == "start-2" && $0.ack.appliedState == .streaming }
    }
    #expect(counts.starts == 1)

    service.send(.stop, id: "stop-1")
    service.send(.stop, id: "stop-2")
    try await eventually("both stop acks") {
        let ids = await service.messages().compactMap { message in
            message.ack.appliedState == .ready ? message.ack.commandID : nil
        }
        return ids.contains("stop-1") && ids.contains("stop-2")
    }
    #expect(counts.stops == 1)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func versionMismatchSurfacesVisibleError() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator(protocolVersion: .UNRECOGNIZED(99))
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        slowRetryDelay: 60,
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    await runtime.start()

    try await eventually("visible protocol error") {
        if case .error(let message) = await runtime.snapshot().state {
            return message.contains("protocol version mismatch")
        }
        return false
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func arkitFrameUsesOneCaptureIDAcrossIndependentStreams() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator(sessionID: "session-a")
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        videoStreamID: "video/wide",
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }

    runtime.submitArkitFrame(
        sourceTimestampNs: 123,
        keyframe: true,
        codecConfigId: 9,
        payload: Data([1, 2, 3]),
        pose: testPose(),
        intrinsics: testIntrinsics()
    )
    try await eventually("video and pose delivered") {
        let videoCount = await service.videos().count
        let poseCount = await service.poses().count
        return videoCount == 1 && poseCount == 1
    }

    let video = try #require(await service.videos().first)
    let pose = try #require(await service.poses().first)
    #expect(video.identity.captureID == pose.identity.captureID)
    #expect(video.identity.streamEpoch == pose.identity.streamEpoch)
    #expect(video.identity.sequence == 1)
    #expect(pose.identity.sequence == 1)
    #expect(pose.identity.streamID == "pose/arkit")
    #expect(video.identity.streamID == "video/wide")
    #expect(pose.pose == testPose())
    #expect(pose.intrinsics == testIntrinsics())

    service.send(.stop, id: "stop")
    try await eventually("ready after stop") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "restart")
    try await eventually("shared epoch advanced") { await runtime.snapshot().epoch == 2 }
    runtime.submitArkitFrame(
        sourceTimestampNs: 456,
        keyframe: true,
        codecConfigId: 10,
        payload: Data([4, 5, 6]),
        pose: testPose(),
        intrinsics: testIntrinsics()
    )
    try await eventually("restarted video and pose delivered") {
        let videoCount = await service.videos().count
        let poseCount = await service.poses().count
        return videoCount == 2 && poseCount == 2
    }
    let restartedVideo = try #require(await service.videos().last)
    let restartedPose = try #require(await service.poses().last)
    #expect(restartedVideo.identity.streamEpoch == 2)
    #expect(restartedPose.identity.streamEpoch == 2)
    #expect(restartedVideo.identity.sequence == 1)
    #expect(restartedPose.identity.sequence == 1)
    #expect(restartedVideo.identity.captureID == restartedPose.identity.captureID)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func poseQueueDropsDoNotDropVideo() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let startAction = StartAction()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        videoCapacity: 5,
        poseCapacity: 2,
        statusInterval: .milliseconds(25),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { startAction.call() }),
        transportFactory: { transport.client }
    )
    startAction.set {
        for value in 1...5 {
            runtime.submitArkitFrame(
                sourceTimestampNs: Int64(value),
                keyframe: value == 1,
                codecConfigId: 1,
                payload: Data([UInt8(value)]),
                pose: testPose(),
                intrinsics: testIntrinsics()
            )
        }
    }
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("retained independent samples") {
        let videos = await service.videos().count
        let poses = await service.poses().count
        return videos == 5 && poses == 2
    }

    #expect(await service.videos().map(\.identity.sequence) == [1, 2, 3, 4, 5])
    #expect(await service.poses().map(\.identity.sequence) == [4, 5])
    #expect(await runtime.snapshot().drops == 0)
    #expect(await runtime.snapshot().poseDrops == 3)
    try await eventually("aggregate pose drops in status") {
        await service.messages().contains { $0.status.localDrops == 3 }
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func codecConfigIDsAreMonotonicAcrossSharedConsumers() {
    let allocator = CodecConfigIDAllocator()
    let otherSourceReference = allocator

    #expect(allocator.allocate() == 1)
    #expect(otherSourceReference.allocate() == 2)
    #expect(allocator.allocate() == 3)
}

@Test func videoQueueDropsDoNotDropPoses() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let startAction = StartAction()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        videoCapacity: 2,
        poseCapacity: 5,
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { startAction.call() }),
        transportFactory: { transport.client }
    )
    startAction.set {
        for value in 1...5 {
            runtime.submitArkitFrame(
                sourceTimestampNs: Int64(value),
                keyframe: value == 1,
                codecConfigId: 1,
                payload: Data([UInt8(value)]),
                pose: testPose(),
                intrinsics: testIntrinsics()
            )
        }
    }
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("retained independent samples") {
        let videos = await service.videos().count
        let poses = await service.poses().count
        return videos == 2 && poses == 5
    }

    #expect(await service.videos().map(\.identity.sequence) == [4, 5])
    #expect(await service.poses().map(\.identity.sequence) == [1, 2, 3, 4, 5])
    #expect(await runtime.snapshot().drops == 3)
    #expect(await runtime.snapshot().poseDrops == 0)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func arkitMatrixEncodingFollowsColumnMajorWorldFromCameraConventions() {
    let halfSqrt2 = Float(0.5).squareRoot()
    let transform = simd_float4x4(columns: (
        SIMD4<Float>(0, 0, -1, 0),
        SIMD4<Float>(0, 1, 0, 0),
        SIMD4<Float>(1, 0, 0, 0),
        SIMD4<Float>(1, 2, 3, 1)
    ))
    let intrinsics = simd_float3x3(columns: (
        SIMD3<Float>(1_500, 0, 0),
        SIMD3<Float>(0, 1_501, 0),
        SIMD3<Float>(960, 540, 1)
    ))

    let metadata = ARKitFrameMetadata(
        transform: transform,
        intrinsics: intrinsics,
        width: 1_920,
        height: 1_080
    )

    #expect(metadata.pose.translationX == 1)
    #expect(metadata.pose.translationY == 2)
    #expect(metadata.pose.translationZ == 3)
    #expect(abs(metadata.pose.quaternionX) < 0.000_001)
    #expect(abs(metadata.pose.quaternionY - Double(halfSqrt2)) < 0.000_001)
    #expect(abs(metadata.pose.quaternionZ) < 0.000_001)
    #expect(abs(metadata.pose.quaternionW - Double(halfSqrt2)) < 0.000_001)
    #expect(metadata.intrinsics.fx == 1_500)
    #expect(metadata.intrinsics.fy == 1_501)
    #expect(metadata.intrinsics.cx == 960)
    #expect(metadata.intrinsics.cy == 540)
    #expect(metadata.intrinsics.width == 1_920)
    #expect(metadata.intrinsics.height == 1_080)
}

@Test func videoSequenceEpochStatusAndCaptureToSendAreTruthful() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator(sessionID: "session-a")
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        statusInterval: .milliseconds(25),
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }

    service.send(.start, id: "start-1")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }
    for byte in 1...3 {
        runtime.submitVideoSample(
            sourceTimestampNs: NodeClock.nowNanoseconds() - 1_000,
            keyframe: byte == 1,
            codecConfigId: 7,
            payload: Data([UInt8(byte)])
        )
    }
    try await eventually("three samples") { await service.videos().count == 3 }
    let firstEpoch = await service.videos()
    #expect(firstEpoch.map(\.identity.sequence) == [1, 2, 3])
    #expect(firstEpoch.allSatisfy { $0.identity.streamEpoch == 1 })
    #expect(firstEpoch.map(\.identity.captureID) == [1, 2, 3])
    #expect(firstEpoch.allSatisfy { $0.identity.sessionID == "session-a" })
    #expect(firstEpoch.allSatisfy { $0.identity.clockDomainID == "mach_absolute" })
    #expect(firstEpoch.allSatisfy { $0.sendTimestampNs >= $0.identity.sourceTimestampNs })
    try await eventually("truthful status") {
        await service.messages().contains { message in
            message.status.state == .streaming
                && message.status.streamEpoch == 1
                && message.status.lastSequence == 3
                && message.status.lastCaptureToSendNs > 0
        }
    }

    service.send(.stop, id: "stop")
    try await eventually("ready after stop") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start-2")
    try await eventually("epoch two") { await runtime.snapshot().epoch == 2 }
    runtime.submitVideoSample(
        sourceTimestampNs: NodeClock.nowNanoseconds() - 1_000,
        keyframe: true,
        codecConfigId: 8,
        payload: Data([9])
    )
    try await eventually("epoch two sample") { await service.videos().count == 4 }
    let restarted = await service.videos().last
    #expect(restarted?.identity.streamEpoch == 2)
    #expect(restarted?.identity.sequence == 1)
    #expect(restarted?.identity.captureID == 1)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func runtimeDropsOldestBeforeSenderStartsAndLeavesSequenceGaps() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let startAction = StartAction()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        videoCapacity: 2,
        statusInterval: .milliseconds(25),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { startAction.call() }),
        transportFactory: { transport.client }
    )
    startAction.set {
        for value in 1...5 {
            runtime.submitVideoSample(
                sourceTimestampNs: NodeClock.nowNanoseconds() - 1_000,
                keyframe: value == 1,
                codecConfigId: 1,
                payload: Data([UInt8(value)])
            )
        }
    }
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("two retained samples") { await service.videos().count == 2 }

    let samples = await service.videos()
    #expect(samples.map(\.identity.sequence) == [4, 5])
    #expect(await runtime.snapshot().drops == 3)
    try await eventually("drop count in status") {
        await service.messages().contains { $0.status.localDrops == 3 && $0.status.lastSequence == 5 }
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func reconnectStopsCaptureHandshakesAgainAndStartsNewEpoch() async throws {
    let firstTransport = InProcessTransport()
    let secondTransport = InProcessTransport()
    let firstService = MockCoordinator(sessionID: "session-1")
    let secondService = MockCoordinator(sessionID: "session-2")
    let firstServer = GRPCServer(transport: firstTransport.server, services: [firstService])
    let secondServer = GRPCServer(transport: secondTransport.server, services: [secondService])
    let firstServerTask = Task { try await firstServer.serve() }
    let secondServerTask = Task { try await secondServer.serve() }
    let factory = InProcessClientFactory([firstTransport.client, secondTransport.client])
    let counts = CallbackCounts()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        backoff: BackoffSchedule(base: 0.01, cap: 0.01, jitterFraction: 0),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(
            onStartCapture: { counts.started() },
            onStopCapture: { counts.stopped() }
        ),
        transportFactory: { try await factory.next() }
    )
    await runtime.start()
    try await eventually("first ready") { await runtime.snapshot().state == .ready }
    firstService.send(.start, id: "first-start")
    try await eventually("first streaming") { counts.starts == 1 }

    firstService.endControl()
    try await eventually("capture stopped on disconnect") { counts.stops == 1 }
    try await eventually("second hello") { await secondService.hellos() == 1 }
    try await eventually("second ready") { await runtime.snapshot().state == .ready }
    secondService.send(.start, id: "second-start")
    try await eventually("stream resumed") {
        let snapshot = await runtime.snapshot()
        return counts.starts == 2 && snapshot.epoch == 2
    }
    runtime.submitVideoSample(
        sourceTimestampNs: NodeClock.nowNanoseconds() - 1_000,
        keyframe: true,
        codecConfigId: 2,
        payload: Data([2])
    )
    try await eventually("second session sample") { await secondService.videos().count == 1 }
    let sample = await secondService.videos().first
    #expect(sample?.identity.sessionID == "session-2")
    #expect(sample?.identity.streamEpoch == 2)
    #expect(sample?.identity.sequence == 1)

    secondService.endControl()
    await runtime.stop()
    firstServer.beginGracefulShutdown()
    secondServer.beginGracefulShutdown()
    _ = await firstServerTask.result
    _ = await secondServerTask.result
}

@Test func recreatedRuntimeContinuesEpochsFromSharedStore() async throws {
    let firstTransport = InProcessTransport()
    let secondTransport = InProcessTransport()
    let firstService = MockCoordinator()
    let secondService = MockCoordinator()
    let firstServer = GRPCServer(transport: firstTransport.server, services: [firstService])
    let secondServer = GRPCServer(transport: secondTransport.server, services: [secondService])
    let firstServerTask = Task { try await firstServer.serve() }
    let secondServerTask = Task { try await secondServer.serve() }
    let epochStore = InMemoryEpochStore()
    let identity = NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide")

    let firstRuntime = NodeRuntime(
        identity: identity,
        epochStore: epochStore,
        transportFactory: { firstTransport.client }
    )
    await firstRuntime.start()
    try await eventually("first runtime ready") { await firstRuntime.snapshot().state == .ready }
    firstService.send(.start, id: "first-start")
    try await eventually("first runtime streaming") { await firstRuntime.snapshot().epoch == 1 }
    firstService.endControl()
    await firstRuntime.stop()

    let secondRuntime = NodeRuntime(
        identity: identity,
        epochStore: epochStore,
        transportFactory: { secondTransport.client }
    )
    await secondRuntime.start()
    try await eventually("second runtime ready") { await secondRuntime.snapshot().state == .ready }
    secondService.send(.start, id: "second-start")
    try await eventually("second runtime advances epoch") { await secondRuntime.snapshot().epoch == 2 }

    secondService.endControl()
    await secondRuntime.stop()
    firstServer.beginGracefulShutdown()
    secondServer.beginGracefulShutdown()
    _ = await firstServerTask.result
    _ = await secondServerTask.result
}

@Test func failedCaptureStartAcknowledgesReadyWithError() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { throw TestCaptureError.startFailed }),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }

    service.send(.start, id: "start-fails")
    try await eventually("failed start ack") {
        await service.messages().contains {
            $0.ack.commandID == "start-fails"
                && $0.ack.appliedState == .ready
                && $0.ack.error.contains("startFailed")
        }
    }
    #expect(await runtime.snapshot().state == .ready)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func videoRPCFailureStopsCaptureAndReconnectsWithNewEpoch() async throws {
    let firstTransport = InProcessTransport()
    let secondTransport = InProcessTransport()
    let firstService = MockCoordinator(sessionID: "session-1", failVideoRPC: true)
    let secondService = MockCoordinator(sessionID: "session-2")
    let firstServer = GRPCServer(transport: firstTransport.server, services: [firstService])
    let secondServer = GRPCServer(transport: secondTransport.server, services: [secondService])
    let firstServerTask = Task { try await firstServer.serve() }
    let secondServerTask = Task { try await secondServer.serve() }
    let factory = InProcessClientFactory([firstTransport.client, secondTransport.client])
    let counts = CallbackCounts()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        backoff: BackoffSchedule(base: 0.01, cap: 0.01, jitterFraction: 0),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(
            onStartCapture: { counts.started() },
            onStopCapture: { counts.stopped() }
        ),
        transportFactory: { try await factory.next() }
    )
    await runtime.start()
    try await eventually("first ready") { await runtime.snapshot().state == .ready }
    firstService.send(.start, id: "first-start")
    try await eventually("first capture starts") { counts.starts == 1 }
    runtime.submitVideoSample(
        sourceTimestampNs: NodeClock.nowNanoseconds(),
        keyframe: true,
        codecConfigId: 1,
        payload: Data([1])
    )

    try await eventually("failed video stops capture") {
        let state = await runtime.snapshot().state
        return counts.stops == 1 && state != .streaming
    }
    try await eventually("runtime reconnects") { await secondService.hellos() == 1 }
    try await eventually("second ready") { await runtime.snapshot().state == .ready }
    secondService.send(.start, id: "second-start")
    try await eventually("second capture uses a fresh epoch") {
        let snapshot = await runtime.snapshot()
        return counts.starts == 2 && snapshot.state == .streaming && snapshot.epoch == 2
    }

    secondService.endControl()
    await runtime.stop()
    firstService.endControl()
    firstServer.beginGracefulShutdown()
    secondServer.beginGracefulShutdown()
    _ = await firstServerTask.result
    _ = await secondServerTask.result
}

@Test func poseRPCFailureStopsCaptureAndReconnectsWithNewEpoch() async throws {
    let firstTransport = InProcessTransport()
    let secondTransport = InProcessTransport()
    let firstService = MockCoordinator(sessionID: "session-1", failPoseRPC: true)
    let secondService = MockCoordinator(sessionID: "session-2")
    let firstServer = GRPCServer(transport: firstTransport.server, services: [firstService])
    let secondServer = GRPCServer(transport: secondTransport.server, services: [secondService])
    let firstServerTask = Task { try await firstServer.serve() }
    let secondServerTask = Task { try await secondServer.serve() }
    let factory = InProcessClientFactory([firstTransport.client, secondTransport.client])
    let counts = CallbackCounts()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        backoff: BackoffSchedule(base: 0.01, cap: 0.01, jitterFraction: 0),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(
            onStartCapture: { counts.started() },
            onStopCapture: { counts.stopped() }
        ),
        transportFactory: { try await factory.next() }
    )
    await runtime.start()
    try await eventually("first ready") { await runtime.snapshot().state == .ready }
    firstService.send(.start, id: "first-start")
    try await eventually("first capture starts") { counts.starts == 1 }
    runtime.submitArkitFrame(
        sourceTimestampNs: NodeClock.nowNanoseconds(),
        keyframe: true,
        codecConfigId: 1,
        payload: Data([1]),
        pose: testPose(),
        intrinsics: testIntrinsics()
    )
    try await eventually("failed pose RPC starts") {
        await firstService.poseRPCCounts().starts == 1
    }
    try await eventually("failed pose stream stops capture") { counts.stops == 1 }
    try await eventually("runtime reconnects") { await secondService.hellos() == 1 }
    try await eventually("second ready") { await runtime.snapshot().state == .ready }
    secondService.send(.start, id: "second-start")
    try await eventually("second capture uses a fresh epoch") {
        let snapshot = await runtime.snapshot()
        return counts.starts == 2 && snapshot.state == .streaming && snapshot.epoch == 2
    }

    secondService.endControl()
    await runtime.stop()
    firstService.endControl()
    firstServer.beginGracefulShutdown()
    secondServer.beginGracefulShutdown()
    _ = await firstServerTask.result
    _ = await secondServerTask.result
}

@Test func ultrawideNeverStartsPoseRPCAndStopsAfterVideoSender() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let observation = StopOrderObservation()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStopCapture: {
            let videoEnded = await service.videoRPCCounts().ends == 1
            let poseNeverStarted = await service.poseRPCCounts().starts == 0
            observation.record(senderEnded: videoEnded && poseNeverStarted)
        }),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("video RPC active") {
        let videoStarted = await service.videoRPCCounts().starts == 1
        return videoStarted
    }
    #expect(await service.poseRPCCounts().starts == 0)

    service.send(.stop, id: "stop")
    try await eventually("stop ack") {
        await service.messages().contains {
            $0.ack.commandID == "stop" && $0.ack.appliedState == .ready
        }
    }
    #expect(observation.didObserveSenderEnd)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}
