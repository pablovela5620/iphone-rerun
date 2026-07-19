import Foundation
import GRPCCore
import GRPCInProcessTransport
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

private func fileListing(at directory: URL) throws -> [String: Int] {
    let files = try FileManager.default.contentsOfDirectory(
        at: directory, includingPropertiesForKeys: [.fileSizeKey]
    )
    return try Dictionary(uniqueKeysWithValues: files.map { file in
        let size = try file.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
        return (file.lastPathComponent, size)
    })
}

private actor MockTransferService: IphoneRerun_V1_TransferService.SimpleServiceProtocol {
    private let failuresBeforeSuccess: Int
    private var calls = 0
    private var inventories: [IphoneRerun_V1_TransferInventory] = []

    init(failuresBeforeSuccess: Int = 0) {
        self.failuresBeforeSuccess = failuresBeforeSuccess
    }

    func callCount() -> Int { calls }
    func inventoryCount() -> Int { inventories.count }
    func lastInventory() -> IphoneRerun_V1_TransferInventory? { inventories.last }
    func lastSuccessfulInventory() -> IphoneRerun_V1_TransferInventory? { inventories.last }
    func recordingIDs() -> [String] { inventories.map(\.recordingID) }

    func reportInventory(
        request: IphoneRerun_V1_TransferInventory,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_TransferPlan {
        calls += 1
        if calls <= failuresBeforeSuccess { throw RetryTransferError.firstInventory }
        inventories.append(request)
        return verifiedPlan(for: request)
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
        return verifiedPlan(for: request)
    }

    func uploadSegment(
        request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
        response: RPCWriter<IphoneRerun_V1_SegmentAck>,
        context: ServerContext
    ) async throws {}
}

private actor BlockingUploadTransferService:
    IphoneRerun_V1_TransferService.SimpleServiceProtocol
{
    private var uploadBegan = false
    private var released = false

    func uploadStarted() -> Bool { uploadBegan }
    func release() { released = true }

    func reportInventory(
        request: IphoneRerun_V1_TransferInventory,
        context: ServerContext
    ) async throws -> IphoneRerun_V1_TransferPlan {
        var plan = IphoneRerun_V1_TransferPlan()
        plan.recordingID = request.recordingID
        plan.segments = request.segments.map { descriptor in
            var item = IphoneRerun_V1_SegmentPlan()
            item.segmentID = descriptor.segmentID
            return item
        }
        return plan
    }

    func uploadSegment(
        request: RPCAsyncSequence<IphoneRerun_V1_SegmentChunk, any Swift.Error>,
        response: RPCWriter<IphoneRerun_V1_SegmentAck>,
        context: ServerContext
    ) async throws {
        uploadBegan = true
        while !released {
            try await Task.sleep(for: .milliseconds(10))
        }
    }
}

@Test func publicStopClearsBackgroundTransfer() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("public-stop-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    try await makeSealedRecording(root: root, recordingID: "public-stop-recording")
    let service = MockCoordinator()
    let transferService = CancellationTrackingTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        recordingStorageRoot: root,
        service: service,
        additionalServices: [transferService]
    ) { _, runtime in
        await runtime.start()
        try await eventually("background transfer begins") {
            await transferService.callCount() == 1
        }

        await runtime.stop()

        #expect(await runtime.transferTask == nil)
        #expect(await transferService.callCount() == 1)
    }
}

private enum RetryTransferError: Error {
    case firstInventory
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

@Test func deleteRecordingsPreservesActiveCaptureAndAcknowledgesCurrentState() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("delete-recordings-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    try await makeSealedRecording(root: root, recordingID: "sealed-one")
    try await makeSealedRecording(root: root, recordingID: "sealed-two")

    let suite = "delete-recordings-tests-\(UUID().uuidString)"
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    let defaults = try #require(UserDefaults(suiteName: suite))
    defaults.set("active-recording", forKey: "StreamCore.activeRecording.node-1")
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
        service.send(.start, id: "start")
        try await eventually("streaming") { await runtime.snapshot().state == .streaming }

        service.send(.deleteRecordings, id: "delete-recordings")

        try await eventually("deletion ack") {
            await service.messages().contains {
                $0.ack.commandID == "delete-recordings"
                    && $0.ack.appliedState == .streaming
                    && $0.ack.error.isEmpty
            }
        }
        let remaining = try FileManager.default.contentsOfDirectory(
            at: root, includingPropertiesForKeys: [.isDirectoryKey]
        ).map(\.lastPathComponent).sorted()
        #expect(remaining == ["active-recording"])
        #expect(await runtime.snapshot().state == .streaming)
    }
}

@Test func deleteRecordingsPreservesOnlyAnInFlightTransferSegment() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("delete-during-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    try await makeSealedRecording(root: root, recordingID: "a-in-flight")
    try await makeSealedRecording(root: root, recordingID: "z-delete")

    let service = MockCoordinator()
    let transferService = BlockingUploadTransferService()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        recordingStorageRoot: root,
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }
        try await eventually("segment upload begins") {
            await transferService.uploadStarted()
        }

        service.send(.deleteRecordings, id: "delete-during-transfer")

        try await eventually("deletion ack") {
            await service.messages().contains {
                $0.ack.commandID == "delete-during-transfer"
                    && $0.ack.appliedState == .ready
                    && $0.ack.error.isEmpty
            }
        }
        let remaining = try FileManager.default.contentsOfDirectory(
            at: root, includingPropertiesForKeys: nil
        ).map(\.lastPathComponent).sorted()
        #expect(remaining == ["a-in-flight"])
        let protectedFiles = try FileManager.default.contentsOfDirectory(
            at: root.appendingPathComponent("a-in-flight"),
            includingPropertiesForKeys: nil
        ).map(\.lastPathComponent).sorted()
        #expect(protectedFiles == ["segment-000000.mcap"])
        await transferService.release()
    }
}

@Test func deleteRecordingsAcknowledgesFilesystemFailureWithoutChangingState() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("delete-recordings-file-\(UUID().uuidString)")
    try Data([1]).write(to: root)
    defer { try? FileManager.default.removeItem(at: root) }

    let service = MockCoordinator()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        transferAttemptLimit: 1,
        epochStore: InMemoryEpochStore(),
        recordingStorageRoot: root,
        service: service
    ) { service, runtime in
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }

        service.send(.deleteRecordings, id: "delete-fails")

        try await eventually("failure ack") {
            await service.messages().contains {
                $0.ack.commandID == "delete-fails"
                    && $0.ack.appliedState == .ready
                    && !$0.ack.error.isEmpty
            }
        }
        #expect(await runtime.snapshot().state == .ready)
    }
}

// Regression: a relaunched node must drain sealed segments on Welcome without
// manufacturing a capture merely to create a recorder.
@Test func welcomeAfterRelaunchReportsPendingSealedSegmentsWhileIdle() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("relaunch-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let recordingID = "resumed-recording"
    try await makeSealedRecording(root: root, recordingID: recordingID)

    let suite = "relaunch-transfer-tests-\(UUID().uuidString)"
    defer { UserDefaults(suiteName: suite)?.removePersistentDomain(forName: suite) }
    let defaults = try #require(UserDefaults(suiteName: suite))
    defaults.set(recordingID, forKey: "StreamCore.activeRecording.node-1")

    let service = MockCoordinator()
    let transferService = MockTransferService()
    let counts = CallbackCounts()
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        epochStore: InMemoryEpochStore(),
        callbacks: NodeRuntimeCallbacks(onStartCapture: { counts.started() }),
        recordingStorageRoot: root,
        recordingDefaults: defaults,
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
        let recordingDirectory = root.appendingPathComponent(recordingID, isDirectory: true)
        let listingBeforeConnect = try fileListing(at: recordingDirectory)
        await runtime.start()
        try await eventually("ready") { await runtime.snapshot().state == .ready }
        try await eventually("inventory reported while idle") {
            await transferService.inventoryCount() > 0
        }
        let inventory = try #require(await transferService.lastInventory())
        #expect(inventory.recordingID == recordingID)
        #expect(inventory.segments.contains { $0.segmentID == "segment-000000" })
        try await eventually("inactive recording status") {
            await service.messages().contains { message in
                if case .status(let status)? = message.msg { return !status.recording.active }
                return false
            }
        }
        let reportedRecordingStates = await service.messages().compactMap { message in
            switch message.msg {
            case .hello(let hello)?: hello.recording
            case .status(let status)?: status.recording
            default: nil
            }
        }
        #expect(reportedRecordingStates.allSatisfy { !$0.active })
        #expect(try fileListing(at: recordingDirectory) == listingBeforeConnect)
        #expect(await runtime.snapshot().state == .ready)
        #expect(counts.starts == 0)
    }
}

@Test func laterStartTransfersStrandedCompletedRecording() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("stranded-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    try await makeSealedRecording(root: root, recordingID: "stranded-recording")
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

@Test func welcomeTransferRetriesFailedInventory() async throws {
    let root = FileManager.default.temporaryDirectory
        .appendingPathComponent("retry-transfer-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    try await makeSealedRecording(root: root, recordingID: "retry-recording")

    let service = MockCoordinator()
    let transferService = MockTransferService(failuresBeforeSuccess: 1)
    try await withRuntimeHarness(
        identity: NodeIdentity(nodeID: "node-1", model: "iPhone", camera: "ultrawide"),
        statusInterval: .milliseconds(10),
        transferBackoff: BackoffSchedule(base: 0.05, cap: 0.05, jitterFraction: 0),
        transferAttemptLimit: 2,
        epochStore: InMemoryEpochStore(), recordingStorageRoot: root,
        service: service,
        additionalServices: [transferService]
    ) { service, runtime in
        await runtime.start()
        try await eventually("transfer error reported") {
            await service.messages().contains { !$0.status.lastError.isEmpty }
        }
        try await eventually("inventory retried", timeout: .seconds(3)) {
            await transferService.callCount() >= 2
        }
        try await eventually("transfer error cleared") {
            let statuses = await service.messages().compactMap { message in
                if case .status(let status)? = message.msg { status } else { nil }
            }
            return statuses.last?.lastError.isEmpty == true
        }
        let inventory = try #require(await transferService.lastSuccessfulInventory())
        #expect(inventory.recordingID == "retry-recording")
        #expect(inventory.segments.contains { $0.segmentID == "segment-000000" })
        #expect(await runtime.snapshot().state == .ready)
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
    try await makeSealedRecording(root: root, recordingID: recordingID)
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
