import Foundation
import GRPCCore
import GRPCInProcessTransport
import LocalRecorder
import SensorProto
import simd
import Synchronization
import Testing
@testable import StreamCore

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

private actor RetryingTransferService: IphoneRerun_V1_TransferService.SimpleServiceProtocol {
    private var calls = 0

    func callCount() -> Int { calls }

    func reportInventory(
        request: IphoneRerun_V1_TransferInventory,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_TransferPlan {
        calls += 1
        if calls == 1 {
            throw RPCError(code: .unavailable, message: "intentional transfer failure")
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

@Test func failedRecorderStartRejectsCaptureAndAcknowledgesReady() async throws {
    let service = MockCoordinator()
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("recorder-root-file-\(UUID().uuidString)")
    try Data([1]).write(to: root)
    let counts = CallbackCounts()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { counts.started() }),
        recordingStorageRoot: root,
        service: service
    ) { service, runtime in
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
    }
}

// Regression (Phase 0): a relaunched node that connects but never starts a
// capture must still drain sealed segments from previous runs at welcome
// time — pending uploads may not wait for a Start that never comes, and the
// drain must not manufacture a capture as a side effect of connecting.
@Test func idleWelcomeDrainsPendingSealedSegmentsWithoutStart() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("idle-drain-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let prior = try RecorderActor(
        storageRoot: root, recordingID: "idle-recording", nodeID: "node-1", clockID: "clock"
    )
    try await prior.start()
    await prior.record(RecordedSample(
        streamID: "video/ultrawide", protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0", epoch: 1, sequence: 1, isVideo: true, keyframe: true,
        data: Data(repeating: 0x42, count: 512), ingestTimeNs: 10
    ))
    await prior.finish()

    let counts = CallbackCounts()
    let service = MockCoordinator()
    let transferService = MockTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { counts.started() }),
        recordingStorageRoot: root,
        service: service,
        additionalServices: [transferService]
    ) { _, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }

        try await eventually("inventory reported while idle") {
            await transferService.inventoryCount() > 0
        }
        let inventory = try #require(await transferService.lastInventory())
        #expect(inventory.recordingID == "idle-recording")
        #expect(inventory.segments.contains { $0.segmentID == "segment-000000" })
        #expect(counts.starts == 0)
        #expect(await runtime.snapshot().state == .ready)
    }
}

@Test func failedIdleTransferReportsErrorAndRetriesWithoutStart() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("idle-retry-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let prior = try RecorderActor(
        storageRoot: root, recordingID: "retry-recording", nodeID: "node-1", clockID: "clock"
    )
    try await prior.start()
    await prior.record(RecordedSample(
        streamID: "video/ultrawide", protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0", epoch: 1, sequence: 1, isVideo: true, keyframe: true,
        data: Data([1]), ingestTimeNs: 1
    ))
    await prior.finish()

    let service = MockCoordinator()
    let transferService = RetryingTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        statusInterval: .milliseconds(25),
        epochStore: InMemoryEpochStore(),
        recordingStorageRoot: root,
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
        await runtime.start()
        try await eventually("transfer error reported") {
            await service.messages().contains {
                $0.status.lastError.contains("intentional transfer failure")
            }
        }
        try await eventually("idle transfer retried") {
            await transferService.callCount() >= 2
        }
        #expect(await runtime.snapshot().state == .ready)
    }
}

// A relaunched node with a resumable recording drains it at welcome time and
// still starts a fresh capture normally afterwards.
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

    let service = MockCoordinator()
    let transferService = MockTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        recordingStorageRoot: root,
        recordingDefaults: defaults,
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }
        try await eventually("inventory reported at welcome") {
            await transferService.recordingIDs().contains(recordingID)
        }
        let inventory = try #require(await transferService.lastInventory())
        #expect(inventory.segments.contains { $0.segmentID == "segment-000000" })

        service.send(.start, id: "start")
        try await eventually("streaming after drain") {
            await runtime.snapshot().state == .streaming
        }
    }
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
    let service = MockCoordinator()
    let transferService = MockTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        recordingDefaults: UserDefaults(suiteName: suite),
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }

        service.send(.start, id: "start")

        try await eventually("stranded recording inventory") {
            await transferService.recordingIDs().contains("stranded-recording")
        }
    }
}

@Test func stopRetainsDefaultsForIncompleteRecording() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("incomplete-stop-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let suite = "incomplete-stop-tests-\(UUID().uuidString)"
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    let defaults = try #require(UserDefaults(suiteName: suite))
    let key = "StreamCore.activeRecording.node-1"
    let service = MockCoordinator()
    let transferService = MockTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        recordingDefaults: UserDefaults(suiteName: suite),
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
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
    }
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
    let service = MockCoordinator()
    let transferService = CancellationTrackingTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        recordingDefaults: defaults,
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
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
    }
}
