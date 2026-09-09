import Foundation
import GRPCCore
import GRPCInProcessTransport
import LocalRecorder
import SensorProto
import simd
import Synchronization
import Testing
@testable import StreamCore

@Test func dualVideoUsesIndependentRPCsSequencesAndTelemetry() async throws {
    let service = MockCoordinator()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-dual", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/wide", supported: true),
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
        ]),
        statusInterval: .milliseconds(10),
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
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
    }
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
    let service = MockCoordinator()
    try await withRuntimeHarness(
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
        service: service
    ) { service, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }
        service.send(.start, id: "start")
        try await eventually("streaming") { await runtime.snapshot().state == .streaming }

        var attitude = IphoneRerun_V1_DeviceAttitude()
        attitude.quaternionW = 1
        runtime.submitMotionPose(sourceTimestampNs: 100, attitude: attitude)
        runtime.submitMotionPose(sourceTimestampNs: 200, attitude: attitude)
        try await eventually("motion attitudes delivered") { await service.poses().count == 2 }

        let poses = await service.poses()
        #expect(poses.map(\.identity.streamID) == ["pose/motion", "pose/motion"])
        #expect(poses.map(\.identity.sequence) == [1, 2])
        #expect(poses.map(\.identity.captureID) == [1, 2])
        #expect(poses.allSatisfy { $0.identity.streamEpoch == 1 })
        #expect(poses.allSatisfy {
            if case .attitude? = $0.pose { return true }
            return false
        })
    }
}

@Test func enabledSyntheticDepthAndConfidenceShareArkitCaptureIdentity() async throws {
    let service = MockCoordinator(sessionID: "session-depth")
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "arkit-rgb"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
            NodeStreamCapability(streamID: "pose/arkit", supported: true),
            NodeStreamCapability(streamID: "depth/arkit", supported: true),
            NodeStreamCapability(streamID: "confidence/arkit", supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        service: service
    ) { service, runtime in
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
            world: testWorldPose(),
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
        #expect(depth.encoding == .pngUint16Millimeters)
        #expect(depth.data.starts(with: [137, 80, 78, 71, 13, 10, 26, 10]))
        #expect(depth.unitScale == 0.001)
        #expect(depth.invalidValue == 0)
        #expect(depth.rowStrideBytes == 4)
        #expect(confidence.rowStrideBytes == 2)
    }
}

@Test func supportedLidarDepthWinsOverEarlierUnsupportedArkitDepth() async throws {
    let service = MockCoordinator(sessionID: "session-lidar")
    let configuredDepth = Mutex(false)
    try await withRuntimeHarness(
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
        service: service
    ) { service, runtime in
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
    }
}
