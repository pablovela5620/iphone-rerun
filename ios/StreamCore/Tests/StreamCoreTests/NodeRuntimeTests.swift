import Foundation
import GRPCCore
import GRPCInProcessTransport
import LocalRecorder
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

@Test func nodeGlobalEpochStoreMigratesMaximumLegacyVideoEpoch() {
    let suiteName = "epoch-migration-\(UUID().uuidString)"
    let defaults = UserDefaults(suiteName: suiteName)!
    defer { defaults.removePersistentDomain(forName: suiteName) }
    defaults.set(NSNumber(value: 8), forKey: "legacy.wide")
    defaults.set(NSNumber(value: 5), forKey: "legacy.ultrawide")

    let store = UserDefaultsEpochStore(
        defaults: defaults,
        key: "node.global",
        migratingLegacyKeys: ["legacy.wide", "legacy.ultrawide"]
    )

    #expect(store.load() == 8)
    #expect(store.next() == 9)
}

// The timeout only bounds the worst case — the loop returns as soon as the
// condition holds — so it is sized for loaded CI runners, not local runs.
private func eventually(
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

private actor MockCoordinator: IphoneRerun_V1_CoordinatorService.SimpleServiceProtocol {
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
        protocolVersion: IphoneRerun_V1_ProtocolVersion = .protocolVersion5,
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

        guard protocolVersion == .protocolVersion5 else {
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

private func testCalibration(
    streamID: String,
    parentStreamID: String = ""
) -> IphoneRerun_V1_CameraCalibration {
    var calibration = IphoneRerun_V1_CameraCalibration()
    calibration.streamID = streamID
    calibration.intrinsics = testIntrinsics()
    calibration.parentStreamID = parentStreamID
    calibration.parentFromCamera = parentStreamID.isEmpty
        ? [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
        : [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, -0.014, 0, 0, 1]
    calibration.calibrationID = 1
    return calibration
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

@Test func runtimeStreamMapsVideoIDsToCalibrationIDs() {
    #expect(NodeRuntimeStream.videoPrefix == "video/")
    #expect(NodeRuntimeStream.calibrationStreamID(forVideo: "video/wide") == "calibration/wide")
    #expect(
        NodeRuntimeStream.calibrationStreamID(forVideo: "video/ultrawide")
            == "calibration/ultrawide"
    )
}

@Test func helloCapabilitiesAndUnsupportedConfigurationAreTruthfulAndIdempotent() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let capabilities = NodeCapabilities(streams: [
        NodeStreamCapability(streamID: "video/ultrawide", supported: true),
        NodeStreamCapability(streamID: "pose/arkit", supported: true),
        NodeStreamCapability(streamID: "imu/motion", supported: true),
        NodeStreamCapability(
            streamID: "depth/arkit",
            supported: false,
            detail: "no LiDAR/sceneDepth on this device"
        ),
        NodeStreamCapability(
            streamID: "confidence/arkit",
            supported: false,
            detail: "no LiDAR/sceneDepth on this device"
        ),
    ])
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        capabilities: capabilities,
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }

    let hello = try #require(await service.messages().compactMap { message in
        if case .hello(let hello)? = message.msg { hello } else { nil }
    }.first)
    #expect(hello.capabilities.streams.map(\.streamID) == capabilities.streams.map(\.streamID))
    #expect(hello.capabilities.streams.first { $0.streamID == "depth/arkit" }?.supported == false)
    #expect(runtime.videoStreamIDs == ["video/ultrawide"])
    #expect(runtime.primaryVideoStreamID == "video/ultrawide")

    service.configure([("depth/arkit", true)], id: "config-1")
    service.configure([("depth/arkit", true)], id: "config-2")
    try await eventually("both full configuration acks") {
        let acks = await service.messages().compactMap { message -> IphoneRerun_V1_ConfigureAck? in
            if case .configureAck(let ack)? = message.msg { ack } else { nil }
        }
        return acks.contains { $0.commandID == "config-1" }
            && acks.contains { $0.commandID == "config-2" }
    }
    let ack = try #require(await service.messages().compactMap { message -> IphoneRerun_V1_ConfigureAck? in
        if case .configureAck(let ack)? = message.msg, ack.commandID == "config-2" { ack } else { nil }
    }.first)
    #expect(ack.applied.streams.count == capabilities.streams.count)
    let depth = try #require(ack.applied.streams.first { $0.streamID == "depth/arkit" })
    #expect(depth.enabled == false)
    #expect(depth.supported == false)
    #expect(depth.detail.contains("no LiDAR"))
    #expect(ack.applied.streams.first { $0.streamID == "video/ultrawide" }?.enabled == true)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func dualVideoUsesIndependentRPCsSequencesAndTelemetry() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-dual", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/wide", supported: true),
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
        ]),
        statusInterval: .milliseconds(10),
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    #expect(runtime.videoStreamIDs == ["video/wide", "video/ultrawide"])
    #expect(runtime.primaryVideoStreamID == "video/wide")
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "dual-start")
    try await eventually("two video RPCs") { await service.videoRPCCounts().starts == 2 }

    for sequence in 1...3 {
        runtime.submitVideoSample(
            streamID: "video/wide", sourceTimestampNs: Int64(sequence),
            keyframe: sequence == 1, codecConfigId: 1, payload: Data([UInt8(sequence)])
        )
        runtime.submitVideoSample(
            streamID: "video/ultrawide", sourceTimestampNs: Int64(sequence),
            keyframe: sequence == 1, codecConfigId: 2, payload: Data([UInt8(sequence + 10)])
        )
    }
    try await eventually("both video streams delivered") {
        let wide = await service.videos(streamID: "video/wide").count
        let ultrawide = await service.videos(streamID: "video/ultrawide").count
        return wide == 3 && ultrawide == 3
    }
    let wide = await service.videos(streamID: "video/wide")
    let ultrawide = await service.videos(streamID: "video/ultrawide")
    #expect(wide.map(\.identity.sequence) == [1, 2, 3])
    #expect(ultrawide.map(\.identity.sequence) == [1, 2, 3])
    let captureIDs = (wide + ultrawide).map(\.identity.captureID)
    #expect(Set(captureIDs).count == 6)
    #expect(Set(captureIDs) == Set(1...6))

    try await eventually("per-stream telemetry") {
        let statuses = await service.messages().compactMap { message -> IphoneRerun_V1_NodeStatus? in
            if case .status(let status)? = message.msg { status } else { nil }
        }
        guard let streams = statuses.last?.streams else { return false }
        let telemetry = Dictionary(uniqueKeysWithValues: streams.map { ($0.streamID, $0) })
        return telemetry["video/wide"]?.lastSequence == 3
            && telemetry["video/ultrawide"]?.lastSequence == 3
            && telemetry["video/wide"]?.localDrops == 0
            && telemetry["video/ultrawide"]?.localDrops == 0
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func captureModeCapabilitiesAdvertiseOnlyTheirPoseStreamEnabled() {
    let dual = NodeCapabilities.captureMode(
        camera: "rear-dual",
        videoStreamIDs: [NodeRuntimeStream.videoWide, NodeRuntimeStream.videoUltraWide],
        supportsImu: true,
        supportsMotionAttitude: true,
        supportsArkitDepth: false,
        supportsLidarDepth: false
    )
    let arkit = NodeCapabilities.captureMode(
        camera: "arkit-rgb",
        videoStreamIDs: [NodeRuntimeStream.videoWide],
        supportsImu: true,
        supportsMotionAttitude: true,
        supportsArkitDepth: false,
        supportsLidarDepth: false
    )

    #expect(dual.capability(for: NodeRuntimeStream.poseMotion)?.supported == true)
    #expect(dual.capability(for: NodeRuntimeStream.pose) == nil)
    #expect(dual.initialAppliedConfiguration().streams.first {
        $0.streamID == NodeRuntimeStream.poseMotion
    }?.enabled == true)
    #expect(arkit.capability(for: NodeRuntimeStream.pose)?.supported == true)
    #expect(arkit.capability(for: NodeRuntimeStream.poseMotion) == nil)
}

@Test func dualMotionAttitudeUsesPoseSenderWithOwnCaptureIdentity() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-dual", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities.captureMode(
            camera: "rear-dual",
            videoStreamIDs: [NodeRuntimeStream.videoWide, NodeRuntimeStream.videoUltraWide],
            supportsImu: false,
            supportsMotionAttitude: true,
            supportsArkitDepth: false,
            supportsLidarDepth: false
        ),
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }

    var attitude = IphoneRerun_V1_CameraPose()
    attitude.quaternionW = 1
    runtime.submitMotionPose(sourceTimestampNs: 100, attitude: attitude)
    runtime.submitMotionPose(sourceTimestampNs: 200, attitude: attitude)
    try await eventually("motion attitudes delivered") { await service.poses().count == 2 }

    let poses = await service.poses()
    #expect(poses.map(\.identity.streamID) == ["pose/motion", "pose/motion"])
    #expect(poses.map(\.identity.sequence) == [1, 2])
    #expect(poses.map(\.identity.captureID) == [1, 2])
    #expect(poses.allSatisfy { $0.identity.streamEpoch == 1 })
    #expect(poses.allSatisfy { !$0.hasIntrinsics })

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func lifecycleGuardRejectsCallbacksFromStoppedGeneration() {
    #expect(CaptureLifecycleGuard.isCurrent(active: true, generation: 4, callbackGeneration: 4))
    #expect(!CaptureLifecycleGuard.isCurrent(active: false, generation: 5, callbackGeneration: 4))
    #expect(!CaptureLifecycleGuard.isCurrent(active: true, generation: 6, callbackGeneration: 4))
}

@Test func calibrationIsReportedAfterStartAckAndResentForNewEpoch() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator(sessionID: "calibration-session")
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let cameras = [
        testCalibration(streamID: "video/wide"),
        testCalibration(streamID: "video/ultrawide", parentStreamID: "video/wide"),
    ]
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-calibration", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/wide", supported: true),
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onProvideCalibration: { cameras }),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start-1")
    try await eventually("first calibration") {
        await service.messages().filter {
            if case .calibration? = $0.msg { true } else { false }
        }.count == 1
    }
    var messages = await service.messages()
    let firstAckIndex = try #require(messages.firstIndex {
        if case .ack(let ack)? = $0.msg { ack.commandID == "start-1" } else { false }
    })
    let firstCalibrationIndex = try #require(messages.firstIndex {
        if case .calibration? = $0.msg { true } else { false }
    })
    #expect(firstAckIndex < firstCalibrationIndex)
    let firstReports = messages.compactMap { message in
        if case .calibration(let report)? = message.msg { report } else { nil }
    }
    let firstReport = try #require(firstReports.first)
    #expect(firstReport.nodeID == "node-calibration")
    #expect(firstReport.sessionID == "calibration-session")
    #expect(firstReport.streamEpoch == 1)
    #expect(firstReport.cameras == cameras)

    service.send(.stop, id: "stop-1")
    try await eventually("ready after stop") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start-2")
    try await eventually("second calibration") {
        await service.messages().filter {
            if case .calibration? = $0.msg { true } else { false }
        }.count == 2
    }
    messages = await service.messages()
    let reports = messages.compactMap { message -> IphoneRerun_V1_CalibrationReport? in
        if case .calibration(let report)? = message.msg { report } else { nil }
    }
    #expect(reports.map(\.streamEpoch) == [1, 2])
    #expect(reports.allSatisfy { $0.cameras == cameras })

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func blockedVideoSenderDoesNotStallIndependentImuDelivery() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator(blockVideoRPC: true)
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
            NodeStreamCapability(streamID: "imu/motion", supported: true),
        ]),
        videoCapacity: 2,
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }

    for value in 1...10 {
        runtime.submitVideoSample(
            streamID: "video/ultrawide",
            sourceTimestampNs: Int64(value),
            keyframe: value == 1,
            codecConfigId: 1,
            payload: Data([UInt8(value)])
        )
    }
    for value in 1...3 {
        runtime.submitImuSample(
            sourceTimestampNs: Int64(value),
            accel: (Double(value), -0.98, 0.002),
            gyro: (0.1, -0.2, 0.3)
        )
    }

    try await eventually("IMU advances while video is blocked") { await service.imus().count == 3 }
    let imu = await service.imus()
    #expect(imu.map(\.identity.sequence) == [1, 2, 3])
    #expect(imu.map(\.identity.captureID) == [1, 2, 3])
    #expect(imu.allSatisfy { $0.identity.streamID == "imu/motion" })
    #expect(imu.allSatisfy { $0.identity.streamEpoch == 1 })

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func videoAndPoseConfigurationCannotLieAboutActiveSenders() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }

    service.configure(
        [("video/ultrawide", false), ("pose/arkit", false)],
        id: "cannot-disable-required"
    )
    try await eventually("truthful configuration ack") {
        await service.messages().contains { message in
            guard message.configureAck.commandID == "cannot-disable-required" else { return false }
            let applied = message.configureAck.applied.streams
            return applied.first { $0.streamID == "video/ultrawide" }?.enabled == true
                && applied.first { $0.streamID == "pose/arkit" }?.enabled == true
        }
    }
    runtime.submitArkitFrame(
        sourceTimestampNs: 1,
        keyframe: true,
        codecConfigId: 1,
        payload: Data([1]),
        pose: testPose(),
        intrinsics: testIntrinsics()
    )
    try await eventually("required senders remain active") {
        let videoCount = await service.videos().count
        let poseCount = await service.poses().count
        return videoCount == 1 && poseCount == 1
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func enabledSyntheticDepthAndConfidenceShareArkitCaptureIdentity() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator(sessionID: "session-depth")
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
            NodeStreamCapability(streamID: "pose/arkit", supported: true),
            NodeStreamCapability(streamID: "depth/arkit", supported: true),
            NodeStreamCapability(streamID: "confidence/arkit", supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.configure([("depth/arkit", true), ("confidence/arkit", true)], id: "depth-on")
    try await eventually("depth configuration applied") {
        await service.messages().contains {
            $0.configureAck.commandID == "depth-on"
                && $0.configureAck.applied.streams.first {
                    $0.streamID == "confidence/arkit"
                }?.enabled == true
        }
    }
    service.send(.start, id: "start")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }

    runtime.submitArkitFrame(
        sourceTimestampNs: 123,
        keyframe: true,
        codecConfigId: 1,
        payload: Data([1]),
        pose: testPose(),
        intrinsics: testIntrinsics(),
        depth: ArkitDepthFrame(
            width: 2,
            height: 1,
            depthMillimetersLE: Data([1, 0, 255, 255]),
            confidence: Data([0, 2])
        )
    )
    try await eventually("depth and confidence delivered") {
        let depthCount = await service.depths().count
        let confidenceCount = await service.confidences().count
        return depthCount == 1 && confidenceCount == 1
    }
    let video = try #require(await service.videos().first)
    let depth = try #require(await service.depths().first)
    let confidence = try #require(await service.confidences().first)
    #expect(depth.identity.captureID == video.identity.captureID)
    #expect(confidence.identity.captureID == depth.identity.captureID)
    #expect(depth.identity.streamEpoch == 1)
    #expect(depth.identity.sequence == 1)
    #expect(confidence.identity.sequence == 1)
    #expect(depth.encoding == .uint16MillimetersLe)
    #expect(depth.unitScale == 0.001)
    #expect(depth.invalidValue == 0)
    #expect(depth.rowStrideBytes == 4)
    #expect(confidence.rowStrideBytes == 2)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func supportedLidarDepthWinsOverEarlierUnsupportedArkitDepth() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator(sessionID: "session-lidar")
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let configuredDepth = Mutex(false)
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/wide", supported: true),
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
            NodeStreamCapability(streamID: "pose/arkit", supported: false),
            NodeStreamCapability(streamID: "imu/motion", supported: true),
            NodeStreamCapability(streamID: "depth/arkit", supported: false),
            NodeStreamCapability(streamID: "confidence/arkit", supported: false),
            NodeStreamCapability(streamID: "depth/lidar", supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onConfigurationChange: { applied in
            configuredDepth.withLock { value in
                value = applied.streams.first { $0.streamID == "depth/lidar" }?.enabled == true
            }
        }),
        transportFactory: { transport.client }
    )
    #expect(runtime.activeDepthStreamID == "depth/lidar")
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.configure([("depth/lidar", true)], id: "lidar-on")
    try await eventually("LiDAR configuration applied") {
        configuredDepth.withLock { $0 }
    }
    service.send(.start, id: "start")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }
    try await eventually("depth sender started") { await service.depthRPCStartCount() == 1 }

    runtime.submitDepthSample(
        sourceTimestampNs: 123,
        packed: PackedDepthBuffer(
            width: 2,
            height: 1,
            rowStrideBytes: 4,
            data: Data([1, 0, 2, 0])
        )
    )
    try await eventually("LiDAR depth delivered") { await service.depths().count == 1 }
    let depth = try #require(await service.depths().first)
    #expect(depth.identity.streamID == "depth/lidar")

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func disablingBlockedOptionalSenderCancelsPromptlyAndPreservesDrops() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator(blockDepthRPC: true)
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let startAction = StartAction()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
            NodeStreamCapability(streamID: "pose/arkit", supported: true),
            NodeStreamCapability(streamID: "depth/arkit", supported: true),
        ]),
        poseCapacity: 1,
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
                intrinsics: testIntrinsics(),
                depth: ArkitDepthFrame(
                    width: 1,
                    height: 1,
                    depthMillimetersLE: Data([1, 0])
                )
            )
        }
    }
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }
    try await Task.sleep(for: .milliseconds(50))

    service.configure([("depth/arkit", false)], id: "depth-off")
    try await eventually("disable ack is not blocked", timeout: .milliseconds(500)) {
        await service.messages().contains { $0.configureAck.commandID == "depth-off" }
    }
    try await eventually("detached depth drops remain cumulative") {
        await service.messages().contains { message in
            message.status.appliedConfiguration.streams.first {
                $0.streamID == "depth/arkit"
            }?.enabled == false && message.status.localDrops >= 4
        }
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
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
    #expect(hello?.protocolVersion == .protocolVersion5)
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
    try await eventually("ready status has no inactive sender telemetry") {
        await service.messages().contains {
            $0.status.state == .ready
                && $0.status.streamEpoch == 1
                && $0.status.streams.isEmpty
        }
    }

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
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: NodeRuntimeStream.videoWide, supported: true),
            NodeStreamCapability(streamID: NodeRuntimeStream.pose, supported: true),
        ]),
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
    runtime.updateHealth(thermalState: .serious, batteryLevel: 0.42)
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }

    service.send(.start, id: "start-1")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }
    for byte in 1...3 {
        runtime.submitVideoSample(
            streamID: "video/ultrawide",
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
                && message.status.thermalState == .serious
                && abs(message.status.batteryLevel - 0.42) < 0.001
                && message.status.streams.first {
                    $0.streamID == "video/ultrawide"
                }?.lastSequence == 3
                && message.status.hasAppliedConfiguration
        }
    }

    service.send(.stop, id: "stop")
    try await eventually("ready after stop") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start-2")
    try await eventually("epoch two") { await runtime.snapshot().epoch == 2 }
    runtime.submitVideoSample(
        streamID: "video/ultrawide",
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
                streamID: "video/ultrawide",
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
        streamID: "video/ultrawide",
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

@Test func failedRecorderStartRejectsCaptureAndAcknowledgesReady() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("recorder-root-file-\(UUID().uuidString)")
    try Data([1]).write(to: root)
    let counts = CallbackCounts()
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { counts.started() }),
        recordingStorageRoot: root,
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }

    service.send(.start, id: "recorder-fails")

    try await eventually("recorder failure ack") {
        await service.messages().contains {
            $0.ack.commandID == "recorder-fails"
                && $0.ack.appliedState == .ready
                && $0.ack.error.contains("recorder:")
        }
    }
    #expect(counts.starts == 0)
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
        streamID: "video/ultrawide",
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

@Test func stopWaitsForInFlightCaptureStartThenTearsItDown() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let counts = CallbackCounts()
    let continuation = Mutex<CheckedContinuation<Void, Never>?>(nil)
    let stopFinished = Mutex(false)
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: NodeRuntimeStream.videoWide, supported: true),
            NodeStreamCapability(streamID: NodeRuntimeStream.videoUltraWide, supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(
            onStartCapture: {
                counts.started()
                await withCheckedContinuation { pending in
                    continuation.withLock { $0 = pending }
                }
            },
            onStopCapture: { counts.stopped() }
        ),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "slow-start")
    try await eventually("capture start entered") { counts.starts == 1 }

    let stopTask = Task {
        await runtime.stop()
        stopFinished.withLock { $0 = true }
    }
    try await Task.sleep(for: .milliseconds(50))
    #expect(!stopFinished.withLock { $0 })
    continuation.withLock { pending in
        pending?.resume()
        pending = nil
    }
    _ = await stopTask.result

    #expect(counts.stops == 1)
    #expect(await runtime.snapshot().state != .streaming)
    service.endControl()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func calibrationReportingRetriesUntilIntrinsicsBecomeAvailable() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let attempts = Mutex(0)
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: NodeRuntimeStream.videoWide, supported: true),
            NodeStreamCapability(streamID: NodeRuntimeStream.videoUltraWide, supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onProvideCalibration: {
            let attempt = attempts.withLock { value in
                value += 1
                return value
            }
            guard attempt >= 2 else { return [] }
            var camera = IphoneRerun_V1_CameraCalibration()
            camera.streamID = NodeRuntimeStream.videoWide
            camera.calibrationID = 2
            return [camera]
        }),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")

    try await eventually("calibration retried", timeout: .seconds(3)) {
        await service.messages().contains {
            if case .calibration(let report)? = $0.msg {
                report.cameras.first?.calibrationID == 2
            } else {
                false
            }
        }
    }
    #expect(attempts.withLock { $0 } >= 2)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func calibrationCanBeRereportedWhenDepthCalibrationArrivesLate() async throws {
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let server = GRPCServer(transport: transport.server, services: [service])
    let serverTask = Task { try await server.serve() }
    let includeDepth = Mutex(false)
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: NodeRuntimeStream.videoWide, supported: true),
            NodeStreamCapability(streamID: NodeRuntimeStream.videoUltraWide, supported: true),
            NodeStreamCapability(streamID: NodeRuntimeStream.depthLidar, supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onProvideCalibration: {
            var calibrations = [testCalibration(streamID: NodeRuntimeStream.videoWide)]
            if includeDepth.withLock({ $0 }) {
                calibrations.append(testCalibration(streamID: NodeRuntimeStream.depthLidar))
            }
            return calibrations
        }),
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("initial video calibration") {
        await service.messages().contains { message in
            message.calibration.cameras.map(\.streamID) == [NodeRuntimeStream.videoWide]
        }
    }

    includeDepth.withLock { $0 = true }
    await runtime.reportCalibration()
    try await eventually("late depth calibration rereported") {
        await service.messages().contains { message in
            message.calibration.cameras.contains {
                $0.streamID == NodeRuntimeStream.depthLidar
            }
        }
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

private actor MockTransferService: IphoneRerun_V1_TransferService.SimpleServiceProtocol {
    private var inventories: [IphoneRerun_V1_TransferInventory] = []

    func inventoryCount() -> Int { inventories.count }
    func lastInventory() -> IphoneRerun_V1_TransferInventory? { inventories.last }
    func recordingIDs() -> [String] { inventories.map(\.recordingID) }

    func reportInventory(
        request: IphoneRerun_V1_TransferInventory,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_TransferPlan {
        inventories.append(request)
        var plan = IphoneRerun_V1_TransferPlan()
        plan.recordingID = request.recordingID
        plan.segments = request.segments.map { descriptor in
            var item = IphoneRerun_V1_SegmentPlan()
            item.segmentID = descriptor.segmentID
            item.verified = true
            item.nextOffset = descriptor.byteSize
            return item
        }
        return plan
    }

    func uploadSegment(
        request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
        response: RPCWriter<IphoneRerun_V1_SegmentAck>,
        context: ServerContext
    ) async throws {}
}

private actor CancellationTrackingTransferService:
    IphoneRerun_V1_TransferService.SimpleServiceProtocol
{
    private var calls = 0

    func callCount() -> Int { calls }

    func reportInventory(
        request: IphoneRerun_V1_TransferInventory,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_TransferPlan {
        calls += 1
        if calls == 1 {
            do {
                try await Task.sleep(for: .seconds(1))
            } catch {
                await withCheckedContinuation { continuation in
                    DispatchQueue.global().asyncAfter(deadline: .now() + 0.1) {
                        continuation.resume()
                    }
                }
                throw error
            }
        }
        var plan = IphoneRerun_V1_TransferPlan()
        plan.recordingID = request.recordingID
        plan.segments = request.segments.map { descriptor in
            var item = IphoneRerun_V1_SegmentPlan()
            item.segmentID = descriptor.segmentID
            item.verified = true
            item.nextOffset = descriptor.byteSize
            return item
        }
        return plan
    }

    func uploadSegment(
        request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
        response: RPCWriter<IphoneRerun_V1_SegmentAck>,
        context: ServerContext
    ) async throws {}
}

// Regression: a relaunched node has no recorder at welcome time, so the
// welcome-time transfer kick is a no-op; the start command must kick the
// transfer once the resumed recorder exists, or pending sealed segments
// from the previous run never upload until Stop.
@Test func startCommandAfterRelaunchReportsPendingSealedSegments() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("relaunch-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let recordingID = "resumed-recording"
    let prior = try RecorderActor(
        storageRoot: root, recordingID: recordingID, nodeID: "node-1", clockID: "clock"
    )
    try await prior.start()
    await prior.record(RecordedSample(
        streamID: "video/ultrawide", protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0", epoch: 1, sequence: 1, isVideo: true, keyframe: true,
        data: Data(repeating: 0x42, count: 512), ingestTimeNs: 10
    ))
    await prior.finish()

    let suite = "relaunch-transfer-tests-\(UUID().uuidString)"
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    let defaults = try #require(UserDefaults(suiteName: suite))
    defaults.set(recordingID, forKey: "StreamCore.activeRecording.node-1")

    let transport = InProcessTransport()
    let service = MockCoordinator()
    let transferService = MockTransferService()
    let server = GRPCServer(transport: transport.server, services: [service, transferService])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        recordingStorageRoot: root,
        recordingDefaults: defaults,
        transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    #expect(await transferService.inventoryCount() == 0)

    service.send(.start, id: "start")
    try await eventually("inventory reported after start") {
        await transferService.inventoryCount() > 0
    }
    let inventory = try #require(await transferService.lastInventory())
    #expect(inventory.recordingID == recordingID)
    #expect(inventory.segments.contains { $0.segmentID == "segment-000000" })

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func laterStartTransfersStrandedCompletedRecording() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("stranded-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let prior = try RecorderActor(
        storageRoot: root, recordingID: "stranded-recording", nodeID: "node-1", clockID: "clock"
    )
    try await prior.start()
    await prior.record(RecordedSample(
        streamID: "video/ultrawide", protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0", epoch: 1, sequence: 1, isVideo: true, keyframe: true,
        data: Data([1]), ingestTimeNs: 1
    ))
    await prior.finish()
    let suite = "stranded-transfer-tests-\(UUID().uuidString)"
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let transferService = MockTransferService()
    let server = GRPCServer(transport: transport.server, services: [service, transferService])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        recordingDefaults: UserDefaults(suiteName: suite), transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }

    service.send(.start, id: "start")

    try await eventually("stranded recording inventory") {
        await transferService.recordingIDs().contains("stranded-recording")
    }

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func stopRetainsDefaultsForIncompleteRecording() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("incomplete-stop-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let suite = "incomplete-stop-tests-\(UUID().uuidString)"
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    let defaults = try #require(UserDefaults(suiteName: suite))
    let key = "StreamCore.activeRecording.node-1"
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let transferService = MockTransferService()
    let server = GRPCServer(transport: transport.server, services: [service, transferService])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        recordingDefaults: UserDefaults(suiteName: suite), transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("streaming") { await runtime.snapshot().state == .streaming }
    let recordingID = try #require(defaults.string(forKey: key))
    runtime.submitVideoSample(
        streamID: "video/ultrawide", sourceTimestampNs: 1,
        keyframe: true, codecConfigId: 1, payload: Data([1])
    )
    try await Task.sleep(for: .milliseconds(100))
    try FileManager.default.createDirectory(
        at: root.appendingPathComponent("\(recordingID)/segment-000000.mcap"),
        withIntermediateDirectories: false
    )

    service.send(.stop, id: "stop")
    try await eventually("stop ack") {
        await service.messages().contains { $0.ack.commandID == "stop" }
    }

    #expect(defaults.string(forKey: key) == recordingID)

    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}

@Test func stopAwaitsCancelledBackgroundTransferBeforeFinalSynchronization() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("serialized-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let recordingID = "serialized-recording"
    let prior = try RecorderActor(
        storageRoot: root, recordingID: recordingID, nodeID: "node-1", clockID: "clock"
    )
    try await prior.start()
    await prior.record(RecordedSample(
        streamID: "video/ultrawide", protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0", epoch: 1, sequence: 1, isVideo: true, keyframe: true,
        data: Data([1]), ingestTimeNs: 1
    ))
    await prior.finish()
    let suite = "serialized-transfer-tests-\(UUID().uuidString)"
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    let defaults = try #require(UserDefaults(suiteName: suite))
    defaults.set(recordingID, forKey: "StreamCore.activeRecording.node-1")
    let transport = InProcessTransport()
    let service = MockCoordinator()
    let transferService = CancellationTrackingTransferService()
    let server = GRPCServer(transport: transport.server, services: [service, transferService])
    let serverTask = Task { try await server.serve() }
    let runtime = NodeRuntime(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        recordingDefaults: defaults, transportFactory: { transport.client }
    )
    await runtime.start()
    try await eventually("ready") { await runtime.snapshot().state == .ready }
    service.send(.start, id: "start")
    try await eventually("background transfer begins") {
        await transferService.callCount() == 1
    }

    service.send(.stop, id: "stop")

    try await eventually("final transfer completes") {
        let calls = await transferService.callCount()
        let messages = await service.messages()
        return calls >= 2 && messages.contains { $0.ack.commandID == "stop" }
    }
    service.endControl()
    await runtime.stop()
    server.beginGracefulShutdown()
    _ = await serverTask.result
}
