import Foundation
import GRPCCore
import GRPCInProcessTransport
import LocalRecorder
import SensorProto
import simd
import Synchronization
import Testing
@testable import StreamCore

private func verifiedPlan(
    for request: IphoneRerun_V1_TransferInventory
) -> IphoneRerun_V1_TransferPlan {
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

private func noOpUploadSegment(
    request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
    response: RPCWriter<IphoneRerun_V1_SegmentAck>
) async throws {}

private extension NodeRuntime {
    func setTransferTaskForTesting(_ task: Task<Void, Never>) {
        transferTask = task
    }
}

private final class TransferExitProbe: Sendable {
    private let exited = Mutex(false)

    func markExited() { exited.withLock { $0 = true } }
    func hasExited() -> Bool { exited.withLock { $0 } }
}

private func delayedTransferTask(probe: TransferExitProbe) -> Task<Void, Never> {
    Task {
        await withCheckedContinuation { continuation in
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.1) {
                continuation.resume()
            }
        }
        probe.markExited()
    }
}

private actor MockTransferService: IphoneRerun_V1_TransferService.SimpleServiceProtocol {
    private var inventories: [IphoneRerun_V1_TransferInventory] = []
    private let requiresUpload: Bool
    private var uploadedBytes = 0

    init(requiresUpload: Bool = false) { self.requiresUpload = requiresUpload }

    func inventoryCount() -> Int { inventories.count }
    func lastInventory() -> IphoneRerun_V1_TransferInventory? { inventories.last }
    func recordingIDs() -> [String] { inventories.map(\.recordingID) }
    func uploadedByteCount() -> Int { uploadedBytes }

    func reportInventory(
        request: IphoneRerun_V1_TransferInventory,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_TransferPlan {
        inventories.append(request)
        guard requiresUpload else { return verifiedPlan(for: request) }
        var plan = verifiedPlan(for: request)
        for index in plan.segments.indices {
            plan.segments[index].verified = false
            plan.segments[index].nextOffset = 0
        }
        return plan
    }

    func uploadSegment(
        request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
        response: RPCWriter<IphoneRerun_V1_SegmentAck>,
        context: ServerContext
    ) async throws {
        var acknowledgement = IphoneRerun_V1_SegmentAck()
        for try await chunk in request {
            uploadedBytes += chunk.data.count
            acknowledgement.segmentID = chunk.segmentID
            acknowledgement.durableOffset = chunk.offset + UInt64(chunk.data.count)
        }
        acknowledgement.verified = true
        try await response.write(acknowledgement)
    }
}

private actor TransferOrderingService:
    IphoneRerun_V1_TransferService.SimpleServiceProtocol
{
    private var calls = 0
    private let finalCall: Int
    private let transferExitProbe: TransferExitProbe
    private var callEvents: [String] = []
    private var finalCallObservedTransferExit = false

    init(finalCall: Int, transferExitProbe: TransferExitProbe) {
        self.finalCall = finalCall
        self.transferExitProbe = transferExitProbe
    }

    func callCount() -> Int { calls }
    func events() -> [String] { callEvents }
    func finalCallFollowedTransferExit() -> Bool { finalCallObservedTransferExit }

    func reportInventory(
        request: IphoneRerun_V1_TransferInventory,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_TransferPlan {
        calls += 1
        let call = calls
        callEvents.append("begin-\(call)")
        if call == finalCall {
            finalCallObservedTransferExit = transferExitProbe.hasExited()
        }
        return verifiedPlan(for: request)
    }

    func uploadSegment(
        request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
        response: RPCWriter<IphoneRerun_V1_SegmentAck>,
        context: ServerContext
    ) async throws {
        try await noOpUploadSegment(request: request, response: response)
    }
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
        return verifiedPlan(for: request)
    }

    func uploadSegment(
        request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
        response: RPCWriter<IphoneRerun_V1_SegmentAck>,
        context: ServerContext
    ) async throws {
        try await noOpUploadSegment(request: request, response: response)
    }
}

private actor AlwaysFailingTransferService:
    IphoneRerun_V1_TransferService.SimpleServiceProtocol
{
    private var calls = 0

    func callCount() -> Int { calls }

    func reportInventory(
        request: IphoneRerun_V1_TransferInventory,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_TransferPlan {
        calls += 1
        throw RPCError(code: .unavailable, message: "persistent transfer failure")
    }

    func uploadSegment(
        request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
        response: RPCWriter<IphoneRerun_V1_SegmentAck>,
        context: ServerContext
    ) async throws {
        try await noOpUploadSegment(request: request, response: response)
    }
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
    let segmentByteCount = try #require(
        (await prior.currentManifest()).segments.first?.byteSize
    )

    let counts = CallbackCounts()
    let service = MockCoordinator()
    let transferService = MockTransferService(requiresUpload: true)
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

        try await eventually("sealed segment uploaded while idle") {
            await transferService.uploadedByteCount() == Int(segmentByteCount)
        }
        let inventory = try #require(await transferService.lastInventory())
        #expect(inventory.recordingID == "idle-recording")
        #expect(inventory.segments.contains { $0.segmentID == "segment-000000" })
        #expect(await transferService.uploadedByteCount() == Int(segmentByteCount))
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
        transferBackoff: BackoffSchedule(base: 0.02, jitterFraction: 0),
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
        let failureMessageCount = await service.messages().count
        try await eventually("successful retry clears transfer error") {
            let laterMessages = await service.messages().dropFirst(failureMessageCount)
            return laterMessages.contains { $0.status.lastError.isEmpty }
        }
        #expect(await runtime.snapshot().state == .ready)
    }
}

@Test func idleTransferStopsAfterBoundedRetries() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("bounded-retry-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let prior = try RecorderActor(
        storageRoot: root, recordingID: "bounded-retry", nodeID: "node-1", clockID: "clock"
    )
    try await prior.start()
    await prior.record(RecordedSample(
        streamID: "video/ultrawide", protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0", epoch: 1, sequence: 1, isVideo: true, keyframe: true,
        data: Data([1]), ingestTimeNs: 1
    ))
    await prior.finish()

    let transferService = AlwaysFailingTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        transferBackoff: BackoffSchedule(base: 0.02, jitterFraction: 0),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        service: MockCoordinator(), additionalServices: [transferService]
    ) { _, runtime in
        await runtime.start()
        try await eventually("bounded transfer attempts complete") {
            await transferService.callCount()
                == NodeRuntime<InProcessTransport.Client>.maxTransferAttempts
        }
        try await Task.sleep(for: .milliseconds(250))
        #expect(
            await transferService.callCount()
                == NodeRuntime<InProcessTransport.Client>.maxTransferAttempts
        )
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

@Test func welcomeDrainsStrandedCompletedRecording() async throws {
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
    ) { _, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }
        try await eventually("stranded recording inventory at welcome") {
            await transferService.recordingIDs().contains("stranded-recording")
        }
        let welcomeInventoryCount = await transferService.inventoryCount()
        #expect(welcomeInventoryCount > 0)
        #expect(
            await transferService.recordingIDs().prefix(welcomeInventoryCount)
                .contains("stranded-recording")
        )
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
    let transferExitProbe = TransferExitProbe()
    let transferService = TransferOrderingService(
        finalCall: 3, transferExitProbe: transferExitProbe
    )
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        recordingDefaults: defaults,
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }
        try await eventually("welcome transfer completes") {
            await transferService.callCount() == 1
        }
        service.send(.start, id: "start")
        try await eventually("start transfer completes") {
            await transferService.callCount() == 2
        }
        await runtime.setTransferTaskForTesting(delayedTransferTask(probe: transferExitProbe))

        service.send(.stop, id: "stop")

        try await eventually("stop ack follows final transfer") {
            let calls = await transferService.callCount()
            let messages = await service.messages()
            return calls == 3 && messages.contains { $0.ack.commandID == "stop" }
        }
        #expect(await transferService.finalCallFollowedTransferExit())
        #expect(await transferService.events() == ["begin-1", "begin-2", "begin-3"])
    }
}

@Test func idleStopCancelsWelcomeDrainThenSynchronizesBeforeAck() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("idle-stop-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let prior = try RecorderActor(
        storageRoot: root, recordingID: "idle-stop", nodeID: "node-1", clockID: "clock"
    )
    try await prior.start()
    await prior.record(RecordedSample(
        streamID: "video/ultrawide", protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0", epoch: 1, sequence: 1, isVideo: true, keyframe: true,
        data: Data([1]), ingestTimeNs: 1
    ))
    await prior.finish()

    let service = MockCoordinator()
    let transferExitProbe = TransferExitProbe()
    let transferService = TransferOrderingService(
        finalCall: 2, transferExitProbe: transferExitProbe
    )
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        service: service, additionalServices: [transferService]
    ) { service, runtime in
        await runtime.start()
        try await eventually("welcome drain completes") {
            await transferService.callCount() == 1
        }
        await runtime.setTransferTaskForTesting(delayedTransferTask(probe: transferExitProbe))

        service.send(.stop, id: "idle-stop")

        try await eventually("idle stop acknowledged") {
            await service.messages().contains { $0.ack.commandID == "idle-stop" }
        }
        #expect(await transferService.finalCallFollowedTransferExit())
        #expect(await transferService.events() == ["begin-1", "begin-2"])
    }
}

@Test func publicStopCancelsAndAwaitsBackgroundTransferTask() async throws {
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(), service: MockCoordinator()
    ) { _, runtime in
        let transferExitProbe = TransferExitProbe()
        await runtime.setTransferTaskForTesting(delayedTransferTask(probe: transferExitProbe))

        await runtime.stop()

        #expect(transferExitProbe.hasExited())
    }
}

@Test func corruptManifestReportsErrorWithoutBlockingValidRecording() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("corrupt-manifest-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let corrupt = root.appendingPathComponent("corrupt", isDirectory: true)
    try FileManager.default.createDirectory(at: corrupt, withIntermediateDirectories: true)
    try Data("not-json".utf8).write(to: corrupt.appendingPathComponent("manifest.json"))
    let prior = try RecorderActor(
        storageRoot: root, recordingID: "valid-recording", nodeID: "node-1", clockID: "clock"
    )
    try await prior.start()
    await prior.record(RecordedSample(
        streamID: "video/ultrawide", protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: "session-0", epoch: 1, sequence: 1, isVideo: true, keyframe: true,
        data: Data([1]), ingestTimeNs: 1
    ))
    await prior.finish()

    let service = MockCoordinator()
    let transferService = MockTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        statusInterval: .milliseconds(25),
        transferBackoff: BackoffSchedule(base: 0.02, jitterFraction: 0),
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        service: service, additionalServices: [transferService]
    ) { service, runtime in
        await runtime.start()
        try await eventually("valid recording inventory") {
            await transferService.recordingIDs().contains("valid-recording")
        }
        try await eventually("corrupt manifest error reported") {
            await service.messages().contains { !$0.status.lastError.isEmpty }
        }
    }
}
