import Foundation
import GRPCCore
import GRPCInProcessTransport
import LocalRecorder
import SensorProto
import simd
import Synchronization
import Testing
@testable import StreamCore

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

@Test func runtimeStreamMapsVideoIDsToCalibrationIDs() {
    #expect(NodeRuntimeStream.videoPrefix == "video/")
    #expect(NodeRuntimeStream.calibrationStreamID(forVideo: "video/wide") == "calibration/wide")
    #expect(
        NodeRuntimeStream.calibrationStreamID(forVideo: "video/ultrawide")
            == "calibration/ultrawide"
    )
}

@Test func helloCapabilitiesAndUnsupportedConfigurationAreTruthfulAndIdempotent() async throws {
    let service = MockCoordinator()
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
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        capabilities: capabilities,
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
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
    }
}

@Test func blockedVideoSenderDoesNotStallIndependentImuDelivery() async throws {
    let service = MockCoordinator(blockVideoRPC: true)
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
            NodeStreamCapability(streamID: "imu/motion", supported: true),
        ]),
        videoCapacity: 2,
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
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
    }
}

@Test func videoAndPoseConfigurationCannotLieAboutActiveSenders() async throws {
    let service = MockCoordinator()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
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
            world: testWorldPose()
        )
        try await eventually("required senders remain active") {
            let videoCount = await service.videos().count
            let poseCount = await service.poses().count
            return videoCount == 1 && poseCount == 1
        }
    }
}

@Test func disablingBlockedOptionalSenderCancelsPromptlyAndPreservesDrops() async throws {
    let service = MockCoordinator(blockDepthRPC: true)
    let startAction = StartAction()
    try await withRuntimeHarness(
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
        service: service
    ) { service, runtime in
        startAction.set {
            for value in 1...5 {
                runtime.submitArkitFrame(
                    sourceTimestampNs: Int64(value),
                    keyframe: value == 1,
                    codecConfigId: 1,
                    payload: Data([UInt8(value)]),
                    world: testWorldPose(),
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
    }
}

@Test func handshakeStartIsIdempotentAndStopIsIdempotent() async throws {
    let service = MockCoordinator()
    let counts = CallbackCounts()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        statusInterval: .milliseconds(50),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(
            onStartCapture: { counts.started() },
            onStopCapture: { counts.stopped() }
        ),
        service: service
    ) { service, runtime in
        await runtime.start()

        try await eventually("runtime ready") { await runtime.snapshot().state == .ready }
        #expect(await service.hellos() == 1)
        let hello = await service.messages().compactMap { message -> IphoneRerun_V1_NodeHello? in
            if case .hello(let hello)? = message.msg { hello } else { nil }
        }.first
        #expect(hello?.protocolVersion == .protocolVersion7)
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
    }
}

@Test func versionMismatchSurfacesVisibleError() async throws {
    let service = MockCoordinator(protocolVersion: .UNRECOGNIZED(99))
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        slowRetryDelay: 60,
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
        await runtime.start()

        try await eventually("visible protocol error") {
            if case .error(let message) = await runtime.snapshot().state {
                return message.contains("protocol version mismatch")
            }
            return false
        }
    }
}

@Test func timePingRepliesWithNodeClockTimestamps() async throws {
    let service = MockCoordinator()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
        await runtime.start()
        try await eventually("runtime ready") { await runtime.snapshot().state == .ready }

        service.timePing(id: "ping-1", coordinatorSendNs: 123_456)
        try await eventually("time pong received") {
            await service.messages().contains { message in
                guard case .timePong(let pong)? = message.msg else { return false }
                return pong.pingID == "ping-1"
                    && pong.coordinatorSendNs == 123_456
                    && pong.nodeReceiveNs > 0
                    && pong.nodeReceiveNs <= pong.nodeSendNs
            }
        }
    }
}

@Test func arkitFrameUsesOneCaptureIDAcrossIndependentStreams() async throws {
    let service = MockCoordinator(sessionID: "session-a")
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: NodeRuntimeStream.videoWide, supported: true),
            NodeStreamCapability(streamID: NodeRuntimeStream.pose, supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }
        service.send(.start, id: "start")
        try await eventually("streaming") { await runtime.snapshot().state == .streaming }

        runtime.submitArkitFrame(
            sourceTimestampNs: 123,
            keyframe: true,
            codecConfigId: 9,
            payload: Data([1, 2, 3]),
            world: testWorldPose()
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
        #expect(pose.world == testWorldPose())

        service.send(.stop, id: "stop")
        try await eventually("ready after stop") { await runtime.snapshot().state == .ready }
        service.send(.start, id: "restart")
        try await eventually("shared epoch advanced") { await runtime.snapshot().epoch == 2 }
        runtime.submitArkitFrame(
            sourceTimestampNs: 456,
            keyframe: true,
            codecConfigId: 10,
            payload: Data([4, 5, 6]),
            world: testWorldPose()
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
    }
}

@Test func poseQueueDropsDoNotDropVideo() async throws {
    let service = MockCoordinator()
    let startAction = StartAction()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        videoCapacity: 5,
        poseCapacity: 2,
        statusInterval: .milliseconds(25),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { startAction.call() }),
        service: service
    ) { service, runtime in
        startAction.set {
            for value in 1...5 {
                runtime.submitArkitFrame(
                    sourceTimestampNs: Int64(value),
                    keyframe: value == 1,
                    codecConfigId: 1,
                    payload: Data([UInt8(value)]),
                    world: testWorldPose()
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
    }
}

@Test func codecConfigIDsAreMonotonicAcrossSharedConsumers() {
    let allocator = CodecConfigIDAllocator()
    let otherSourceReference = allocator

    #expect(allocator.allocate() == 1)
    #expect(otherSourceReference.allocate() == 2)
    #expect(allocator.allocate() == 3)
}

@Test func videoQueueDropsDoNotDropPoses() async throws {
    let service = MockCoordinator()
    let startAction = StartAction()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        videoCapacity: 2,
        poseCapacity: 5,
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { startAction.call() }),
        service: service
    ) { service, runtime in
        startAction.set {
            for value in 1...5 {
                runtime.submitArkitFrame(
                    sourceTimestampNs: Int64(value),
                    keyframe: value == 1,
                    codecConfigId: 1,
                    payload: Data([UInt8(value)]),
                    world: testWorldPose()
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
    }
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

    #expect(metadata.world.translationX == 1)
    #expect(metadata.world.translationY == 2)
    #expect(metadata.world.translationZ == 3)
    #expect(abs(metadata.world.quaternionX) < 0.000_001)
    #expect(abs(metadata.world.quaternionY - Double(halfSqrt2)) < 0.000_001)
    #expect(abs(metadata.world.quaternionZ) < 0.000_001)
    #expect(abs(metadata.world.quaternionW - Double(halfSqrt2)) < 0.000_001)
    #expect(metadata.world.intrinsics.fx == 1_500)
    #expect(metadata.world.intrinsics.fy == 1_501)
    #expect(metadata.world.intrinsics.cx == 960)
    #expect(metadata.world.intrinsics.cy == 540)
    #expect(metadata.world.intrinsics.width == 1_920)
    #expect(metadata.world.intrinsics.height == 1_080)
}

@Test func videoSequenceEpochStatusAndCaptureToSendAreTruthful() async throws {
    let service = MockCoordinator(sessionID: "session-a")
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        statusInterval: .milliseconds(25),
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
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
    }
}

@Test func runtimeDropsOldestBeforeSenderStartsAndLeavesSequenceGaps() async throws {
    let service = MockCoordinator()
    let startAction = StartAction()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        videoCapacity: 2,
        statusInterval: .milliseconds(25),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { startAction.call() }),
        service: service
    ) { service, runtime in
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
    }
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
    let service = MockCoordinator()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { throw TestCaptureError.startFailed }),
        service: service
    ) { service, runtime in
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
    }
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
        world: testWorldPose()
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
    let service = MockCoordinator()
    let observation = StopOrderObservation()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStopCapture: {
            let videoEnded = await service.videoRPCCounts().ends == 1
            let poseNeverStarted = await service.poseRPCCounts().starts == 0
            observation.record(senderEnded: videoEnded && poseNeverStarted)
        }),
        service: service
    ) { service, runtime in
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
    }
}

@Test func stopWaitsForInFlightCaptureStartThenTearsItDown() async throws {
    let service = MockCoordinator()
    let counts = CallbackCounts()
    let continuation = Mutex<CheckedContinuation<Void, Never>?>(nil)
    let stopFinished = BooleanObservation(false)
    try await withRuntimeHarness(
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
        service: service
    ) { service, runtime in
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
    }
}
