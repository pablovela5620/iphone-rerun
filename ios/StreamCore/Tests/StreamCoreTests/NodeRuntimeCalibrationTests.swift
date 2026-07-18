import Foundation
import GRPCCore
import GRPCInProcessTransport
import LocalRecorder
import SensorProto
import simd
import Synchronization
import Testing
@testable import StreamCore

@Test func calibrationIsReportedAfterStartAckAndResentForNewEpoch() async throws {
    let service = MockCoordinator(sessionID: "calibration-session")
    let cameras = [
        testCalibration(streamID: "video/wide"),
        testCalibration(streamID: "video/ultrawide", parentStreamID: "video/wide"),
    ]
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-calibration", model: "iPhone", camera: "rear-dual"),
        capabilities: NodeCapabilities(streams: [
            NodeStreamCapability(streamID: "video/wide", supported: true),
            NodeStreamCapability(streamID: "video/ultrawide", supported: true),
        ]),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onProvideCalibration: { cameras }),
        service: service
    ) { service, runtime in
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
    }
}

@Test func calibrationReportingRetriesUntilIntrinsicsBecomeAvailable() async throws {
    let service = MockCoordinator()
    let attempts = Mutex(0)
    try await withRuntimeHarness(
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
        service: service
    ) { service, runtime in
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
    }
}

@Test func calibrationCanBeRereportedWhenDepthCalibrationArrivesLate() async throws {
    let service = MockCoordinator()
    let includeDepth = Mutex(false)
    try await withRuntimeHarness(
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
        service: service
    ) { service, runtime in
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
    }
}
