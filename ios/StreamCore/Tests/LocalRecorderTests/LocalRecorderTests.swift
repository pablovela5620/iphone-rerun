import CryptoKit
import Foundation
import LocalRecorder
import SensorProto
import Synchronization
import Testing

private func temporaryDirectory() throws -> URL {
    let url = FileManager.default.temporaryDirectory
        .appendingPathComponent("local-recorder-tests-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
    return url
}

private func sample(
    sequence: UInt64, time: UInt64, keyframe: Bool = false,
    bytes: Int = 64, session: String = "session-1",
    streamID: String = "video", epoch: UInt64 = 1
) -> RecordedSample {
    RecordedSample(
        streamID: streamID, protoName: IphoneRerun_V1_VideoSample.protoMessageName,
        sessionID: session, epoch: epoch, sequence: sequence, isVideo: true,
        keyframe: keyframe, data: Data(repeating: UInt8(sequence & 0xff), count: bytes),
        ingestTimeNs: time
    )
}

@Test func recorderIngestsMotionPoseAsGenericTopic() async throws {
    let root = try temporaryDirectory()
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "motion-pose", nodeID: "node", clockID: "mach_absolute"
    )
    try await recorder.start()
    var pose = IphoneRerun_V1_PoseSample()
    pose.identity.streamID = "pose/motion"
    pose.identity.sequence = 1
    pose.attitude.quaternionW = 1
    await recorder.record(RecordedSample(
        streamID: "pose/motion",
        protoName: IphoneRerun_V1_PoseSample.protoMessageName,
        sessionID: "session-1",
        epoch: 1,
        sequence: 1,
        data: try pose.serializedData(),
        ingestTimeNs: 1
    ))
    await recorder.finish()

    let manifest = await recorder.currentManifest()
    let channel = try #require(manifest.segments.first?.channels.first)
    #expect(channel.streamID == "pose/motion")
    #expect(channel.count == 1)
    #expect(channel.sequenceRange.first == 1)
    #expect(channel.sequenceRange.last == 1)
}

@Test func eachVideoChannelWaitsForItsOwnFirstKeyframe() async throws {
    let root = try temporaryDirectory()
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "dual-keyframes", nodeID: "node", clockID: "clock",
        configuration: RecorderConfiguration(targetDurationNs: 3, softSizeBytes: .max)
    )
    try await recorder.start()
    await recorder.record(sample(
        sequence: 1, time: 1, keyframe: true, streamID: "video/wide"
    ))
    await recorder.record(sample(
        sequence: 1, time: 2, streamID: "video/ultrawide"
    ))
    await recorder.record(sample(
        sequence: 2, time: 3, streamID: "video/ultrawide"
    ))
    let checkpointURL = root.appendingPathComponent("dual-keyframes/manifest.json")
    let checkpoint = try JSONDecoder().decode(
        RecordingManifest.self, from: Data(contentsOf: checkpointURL)
    )
    #expect(checkpoint.errors.map { $0.gap?.firstSequence } == [1, 2])
    #expect(await recorder.state().incomplete)
    await recorder.record(sample(
        sequence: 3, time: 4, keyframe: true, streamID: "video/ultrawide"
    ))
    await recorder.record(sample(
        sequence: 4, time: 5, streamID: "video/ultrawide"
    ))
    await recorder.record(sample(
        sequence: 2, time: 6, keyframe: true, streamID: "video/wide"
    ))
    await recorder.record(sample(
        sequence: 5, time: 7, streamID: "video/ultrawide"
    ))
    await recorder.record(sample(
        sequence: 6, time: 8, keyframe: true, streamID: "video/ultrawide"
    ))
    await recorder.finish()

    let manifest = await recorder.currentManifest()
    let firstUltrawide = try #require(manifest.segments[0].channels.first {
        $0.streamID == "video/ultrawide"
    })
    let secondUltrawide = try #require(manifest.segments[1].channels.first {
        $0.streamID == "video/ultrawide"
    })
    #expect(firstUltrawide.sequenceRange.first == 3)
    #expect(firstUltrawide.sequenceRange.last == 4)
    #expect(firstUltrawide.count == 2)
    #expect(secondUltrawide.sequenceRange.first == 6)
    #expect(secondUltrawide.count == 1)
    let gaps = manifest.errors.filter { $0.kind == "awaiting_keyframe" }
    #expect(gaps.map { $0.gap?.firstSequence } == [1, 2, 5])
    #expect(gaps.allSatisfy { $0.gap?.streamID == "video/ultrawide" })
}

@Test func recorderSealsWithManifestSizeAndSHA256() async throws {
    let root = try temporaryDirectory()
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "recording-a", nodeID: "node-a", clockID: "mach_absolute"
    )
    try await recorder.start()
    await recorder.record(sample(sequence: 1, time: 10, keyframe: true))
    await recorder.record(sample(sequence: 2, time: 20))
    await recorder.finish()

    let manifest = await recorder.currentManifest()
    let segment = try #require(manifest.segments.first)
    #expect(segment.state == .sealed)
    let file = root.appendingPathComponent("recording-a/segment-000000.mcap")
    let data = try Data(contentsOf: file)
    let hash = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    #expect(segment.byteSize == data.count)
    #expect(segment.sha256 == hash)
    #expect(manifest.timeBasis == "recorder_monotonic_ns")
    #expect(manifest.sessions.count == 1)
    #expect(manifest.sessions.first?.sessionID == "session-1")
    #expect(manifest.sessions.first?.epochs == [1])
}

@Test func rotationWaitsForKeyframeAndNewSegmentStartsAtThatFrame() async throws {
    let root = try temporaryDirectory()
    let requests = Mutex(0)
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "rotation", nodeID: "node", clockID: "clock",
        configuration: RecorderConfiguration(
            targetDurationNs: 10, softSizeBytes: .max,
            requestKeyframe: { requests.withLock { $0 += 1 } }
        )
    )
    try await recorder.start()
    await recorder.record(sample(sequence: 1, time: 0, keyframe: true))
    await recorder.record(sample(sequence: 2, time: 11))
    await recorder.record(sample(sequence: 3, time: 12))
    await recorder.record(sample(sequence: 4, time: 13, keyframe: true))
    await recorder.finish()

    let manifest = await recorder.currentManifest()
    #expect(requests.withLock { $0 } == 1)
    #expect(manifest.segments.count == 2)
    #expect(manifest.segments[0].channels[0].sequenceRange.last == 3)
    #expect(manifest.segments[1].channels[0].sequenceRange.first == 4)
}

@Test func interruptedPartialIsFrozenAndSameRecordingStartsNewSegment() async throws {
    let root = try temporaryDirectory()
    var first: RecorderActor? = try RecorderActor(
        storageRoot: root, recordingID: "continued", nodeID: "node", clockID: "clock"
    )
    try await first?.start()
    await first?.record(sample(sequence: 1, time: 0, keyframe: true, bytes: 1_100_000))
    first = nil

    let resumed = try RecorderActor(
        storageRoot: root, recordingID: "continued", nodeID: "node", clockID: "clock"
    )
    try await resumed.start()
    let state = await resumed.state()
    let manifest = await resumed.currentManifest()
    #expect(state.recordingID == "continued")
    #expect(state.segmentIndex == 1)
    #expect(manifest.segments[0].state == .recoveryNeeded)
    #expect(manifest.errors.contains { $0.kind == "interrupted_partial" })
}

@Test func interruptedPartialRecoveryIsPersistedDuringInitialization() async throws {
    let root = try temporaryDirectory()
    var first: RecorderActor? = try RecorderActor(
        storageRoot: root, recordingID: "persisted-recovery", nodeID: "node", clockID: "clock"
    )
    try await first?.start()
    await first?.record(sample(sequence: 1, time: 0, keyframe: true, bytes: 1_100_000))
    first = nil

    _ = try RecorderActor(
        storageRoot: root, recordingID: "persisted-recovery", nodeID: "node", clockID: "clock"
    )

    let manifestURL = root.appendingPathComponent("persisted-recovery/manifest.json")
    let persisted = try JSONDecoder().decode(
        RecordingManifest.self, from: Data(contentsOf: manifestURL)
    )
    #expect(persisted.segments[0].state == .recoveryNeeded)
    #expect(persisted.errors.contains { $0.kind == "interrupted_partial" })
}

@Test func initializationAdoptsSealedFileLeftBehindBeforeManifestUpdate() async throws {
    let root = try temporaryDirectory()
    let recordingDirectory = root.appendingPathComponent("sealed-orphan", isDirectory: true)
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "sealed-orphan", nodeID: "node", clockID: "clock"
    )
    try await recorder.start()
    await recorder.record(sample(sequence: 1, time: 0, keyframe: true))
    await recorder.finish()
    let manifestURL = recordingDirectory.appendingPathComponent("manifest.json")
    var stale = try JSONDecoder().decode(
        RecordingManifest.self, from: Data(contentsOf: manifestURL)
    )
    stale.segments[0].state = .open
    stale.segments[0].byteSize = 0
    stale.segments[0].sha256 = ""
    try JSONEncoder().encode(stale).write(to: manifestURL)

    let resumed = try RecorderActor(
        storageRoot: root, recordingID: "sealed-orphan", nodeID: "node", clockID: "clock"
    )

    let adopted = await resumed.currentManifest().segments[0]
    let sealed = recordingDirectory.appendingPathComponent("segment-000000.mcap")
    let data = try Data(contentsOf: sealed)
    let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    #expect(adopted.state == .sealed)
    #expect(adopted.byteSize == data.count)
    #expect(adopted.sha256 == digest)
}

@Test func latchedWriterFailureAggregatesEveryLaterDroppedSampleAtFinish() async throws {
    let root = try temporaryDirectory()
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "post-failure", nodeID: "node", clockID: "clock",
        configuration: RecorderConfiguration(targetDurationNs: 1, softSizeBytes: .max)
    )
    try await recorder.start()
    await recorder.record(sample(sequence: 1, time: 0, keyframe: true))
    await recorder.record(sample(sequence: 2, time: 2))
    let collision = root.appendingPathComponent("post-failure/segment-000000.mcap")
    try FileManager.default.createDirectory(at: collision, withIntermediateDirectories: false)
    await recorder.record(sample(sequence: 3, time: 3, keyframe: true))
    await recorder.record(sample(sequence: 4, time: 4))
    await recorder.record(sample(sequence: 5, time: 5))
    await recorder.finish()

    let manifest = await recorder.currentManifest()
    let error = try #require(manifest.errors.first { $0.kind == "post_failure_drop" })
    #expect(error.gap?.firstSequence == 4)
    #expect(error.gap?.lastSequence == 5)
    #expect(error.gap?.count == 2)
    #expect(!manifest.complete)
}

@Test func finalSealFailureLatchesAndCannotMarkManifestComplete() async throws {
    let root = try temporaryDirectory()
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "failed-finish", nodeID: "node", clockID: "clock"
    )
    try await recorder.start()
    await recorder.record(sample(sequence: 1, time: 0, keyframe: true))
    let collision = root.appendingPathComponent("failed-finish/segment-000000.mcap")
    try FileManager.default.createDirectory(at: collision, withIntermediateDirectories: false)

    await recorder.finish()

    let manifest = await recorder.currentManifest()
    #expect(!manifest.complete)
    #expect(manifest.errors.contains { $0.kind == "writer_failure" })
}

@Test func recorderRejectsExhaustedSegmentIndexWithoutWrapping() async throws {
    let root = try temporaryDirectory()
    let recordingDirectory = root.appendingPathComponent("exhausted", isDirectory: true)
    try FileManager.default.createDirectory(at: recordingDirectory, withIntermediateDirectories: true)
    let manifest = """
    {"manifest_schema_version":1,"recording_id":"exhausted","node_id":"node",
    "sessions":[],"applied_configuration":"{}","capabilities":"{}","clock_id":"clock",
    "time_basis":"recorder_monotonic_ns","segments":[{"index":4294967295,
    "segment_id":"segment-4294967295","state":"sealed","byte_size":1,"sha256":"a",
    "channels":[],"calibration_versions":[],"config_versions":[]}],"errors":[],"complete":false}
    """
    try Data(manifest.utf8).write(
        to: recordingDirectory.appendingPathComponent("manifest.json")
    )
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "exhausted", nodeID: "node", clockID: "clock"
    )

    await #expect(throws: RecorderError.self) { try await recorder.start() }
}

@Test func ingressRecordsRapidMultiStreamSubmissionsInOrder() async throws {
    let root = try temporaryDirectory()
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "ordered", nodeID: "node", clockID: "clock"
    )
    try await recorder.start()
    let ingress = RecorderIngress(recorder: recorder)
    let streams = ["video", "pose", "imu"]
    for sequence in UInt64(1)...400 {
        for stream in streams {
            #expect(ingress.submit(RecordedSample(
                streamID: stream, protoName: IphoneRerun_V1_VideoSample.protoMessageName,
                sessionID: "session-1", epoch: 1, sequence: sequence,
                isVideo: stream == "video", keyframe: stream == "video" && sequence == 1,
                data: Data(repeating: 0xAB, count: 2_000), ingestTimeNs: sequence
            )))
        }
    }
    await ingress.close()
    await recorder.finish()

    let manifest = await recorder.currentManifest()
    #expect(manifest.complete)
    #expect(manifest.errors.isEmpty)
    let channels = Dictionary(grouping: manifest.segments.flatMap(\.channels), by: \.streamID)
    for stream in streams {
        let stats = try #require(channels[stream])
        #expect(stats.map(\.count).reduce(0, +) == 400)
        #expect(stats.first?.sequenceRange.first == 1)
        #expect(stats.last?.sequenceRange.last == 400)
    }
}

@Test func intakeOverflowLatchesFailureAndRecordsExactGap() async throws {
    let root = try temporaryDirectory()
    let recorder = try RecorderActor(
        storageRoot: root, recordingID: "overflow", nodeID: "node", clockID: "clock",
        configuration: RecorderConfiguration(intakeBytes: 100)
    )
    try await recorder.start()
    let ingress = RecorderIngress(recorder: recorder, capacity: 100)
    #expect(!ingress.submit(sample(sequence: 42, time: 0, keyframe: true, bytes: 101)))
    try await Task.sleep(for: .milliseconds(30))
    let state = await recorder.state()
    let manifest = await recorder.currentManifest()
    #expect(state.incomplete)
    #expect(manifest.errors.last?.gap?.firstSequence == 42)
    #expect(manifest.errors.last?.gap?.count == 1)
}

private actor MockTransfer: TransferTransport {
    var plan: IphoneRerun_V1_TransferPlan
    var acknowledgements: [IphoneRerun_V1_SegmentAck]
    var restartOffset: UInt64?
    var reports = 0
    var uploads: [[IphoneRerun_V1_SegmentChunk]] = []

    init(
        plan: IphoneRerun_V1_TransferPlan,
        acknowledgements: [IphoneRerun_V1_SegmentAck],
        restartOffset: UInt64? = nil
    ) {
        self.plan = plan
        self.acknowledgements = acknowledgements
        self.restartOffset = restartOffset
    }

    func reportInventory(_ inventory: IphoneRerun_V1_TransferInventory) -> IphoneRerun_V1_TransferPlan {
        reports += 1
        return plan
    }

    func upload(_ source: TransferChunkSource) async throws -> IphoneRerun_V1_SegmentAck {
        var chunks: [IphoneRerun_V1_SegmentChunk] = []
        while let chunk = try await source.next() { chunks.append(chunk) }
        uploads.append(chunks)
        let acknowledgement = acknowledgements.removeFirst()
        if !acknowledgement.error.isEmpty, let restartOffset, !plan.segments.isEmpty {
            plan.segments[0].nextOffset = restartOffset
        }
        return acknowledgement
    }

    func capturedUploads() -> [[IphoneRerun_V1_SegmentChunk]] { uploads }
}

private func transferFixture(
    root: URL, bytes: Int = 700_000, segmentID: String = "segment-000000"
) throws -> TransferSegment {
    let data = Data(repeating: 7, count: bytes)
    let url = root.appendingPathComponent("\(segmentID).mcap")
    try data.write(to: url)
    var descriptor = IphoneRerun_V1_SegmentDescriptor()
    descriptor.recordingID = "recording"
    descriptor.segmentID = segmentID
    descriptor.byteSize = UInt64(bytes)
    descriptor.sha256 = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    descriptor.state = .sealed
    return TransferSegment(descriptor: descriptor, fileURL: url)
}

@Test func transferResumesFromDurableOffsetAndBoundsChunks() async throws {
    let root = try temporaryDirectory()
    let segment = try transferFixture(root: root)
    var item = IphoneRerun_V1_SegmentPlan()
    item.segmentID = segment.descriptor.segmentID
    item.nextOffset = 300_000
    var plan = IphoneRerun_V1_TransferPlan()
    plan.recordingID = "recording"
    plan.segments = [item]
    var ack = IphoneRerun_V1_SegmentAck()
    ack.segmentID = item.segmentID
    ack.durableOffset = segment.descriptor.byteSize
    ack.verified = true
    let transport = MockTransfer(plan: plan, acknowledgements: [ack])
    let agent = try TransferAgent(
        nodeID: "node", stateURL: root.appendingPathComponent("transfer.json"),
        transport: transport, pace: .zero
    )
    try await agent.synchronize(recordingID: "recording", segments: [segment])
    let chunks = try #require(await transport.capturedUploads().first)
    #expect(chunks.first?.offset == 300_000)
    #expect(chunks.allSatisfy { $0.data.count <= TransferAgent.maximumChunkBytes })
}

@Test func transferSkipsVerifiedAndRestartsRejectedIdentity() async throws {
    let root = try temporaryDirectory()
    let segment = try transferFixture(root: root, bytes: 1_000)
    var item = IphoneRerun_V1_SegmentPlan()
    item.segmentID = segment.descriptor.segmentID
    item.nextOffset = 500
    var plan = IphoneRerun_V1_TransferPlan()
    plan.recordingID = "recording"
    plan.segments = [item]
    var rejected = IphoneRerun_V1_SegmentAck()
    rejected.segmentID = item.segmentID
    rejected.error = "identity mismatch; quarantined"
    var accepted = IphoneRerun_V1_SegmentAck()
    accepted.segmentID = item.segmentID
    accepted.durableOffset = 1_000
    accepted.verified = true
    let transport = MockTransfer(
        plan: plan, acknowledgements: [rejected, accepted], restartOffset: 250
    )
    let agent = try TransferAgent(
        nodeID: "node", stateURL: root.appendingPathComponent("state.json"),
        transport: transport, pace: .zero
    )
    try await agent.synchronize(recordingID: "recording", segments: [segment])
    let uploads = await transport.capturedUploads()
    #expect(uploads.map { $0.first?.offset } == [500, 250])
    #expect(await transport.reports == 2)

    item.verified = true
    plan.segments = [item]
    await transport.setPlan(plan)
    try await agent.synchronize(recordingID: "recording", segments: [segment])
    #expect(await transport.capturedUploads().count == 2)
}

// Regression: the stop-time synchronize used to abort on its first failure,
// stranding every remaining sealed segment and recovery candidate. A
// zero-byte candidate (app died before the writer's first flush) must be
// skipped, and a rejected segment must not block the segments after it.
@Test func transferSkipsEmptyCandidatesAndSurvivesPerSegmentFailures() async throws {
    let root = try temporaryDirectory()
    var empty = try transferFixture(root: root, bytes: 0, segmentID: "segment-000000")
    empty.descriptor.state = .recoveryCandidate
    let doomed = try transferFixture(root: root, bytes: 1_000, segmentID: "segment-000001")
    let good = try transferFixture(root: root, bytes: 1_000, segmentID: "segment-000002")
    var plan = IphoneRerun_V1_TransferPlan()
    plan.recordingID = "recording"
    plan.segments = [empty, doomed, good].map { segment in
        var item = IphoneRerun_V1_SegmentPlan()
        item.segmentID = segment.descriptor.segmentID
        item.nextOffset = 0
        return item
    }
    var rejected = IphoneRerun_V1_SegmentAck()
    rejected.segmentID = doomed.descriptor.segmentID
    rejected.error = "rejected"
    var accepted = IphoneRerun_V1_SegmentAck()
    accepted.segmentID = good.descriptor.segmentID
    accepted.durableOffset = 1_000
    accepted.verified = true
    let transport = MockTransfer(plan: plan, acknowledgements: [rejected, rejected, accepted])
    let agent = try TransferAgent(
        nodeID: "node", stateURL: root.appendingPathComponent("state.json"),
        transport: transport, pace: .zero
    )
    await #expect(throws: TransferError.self) {
        try await agent.synchronize(recordingID: "recording", segments: [empty, doomed, good])
    }
    let uploads = await transport.capturedUploads()
    #expect(uploads.count == 3)
    #expect(uploads.compactMap { $0.first?.segmentID } == [
        "segment-000001", "segment-000001", "segment-000002",
    ])
}

private extension MockTransfer {
    func setPlan(_ value: IphoneRerun_V1_TransferPlan) { plan = value }
}

@Test func transferPausesWhileLiveIsStale() async throws {
    let root = try temporaryDirectory()
    let segment = try transferFixture(root: root, bytes: 1_000)
    var item = IphoneRerun_V1_SegmentPlan()
    item.segmentID = segment.descriptor.segmentID
    var plan = IphoneRerun_V1_TransferPlan()
    plan.recordingID = "recording"
    plan.segments = [item]
    var ack = IphoneRerun_V1_SegmentAck()
    ack.segmentID = item.segmentID
    ack.durableOffset = 1_000
    ack.verified = true
    let transport = MockTransfer(plan: plan, acknowledgements: [ack])
    let paused = Mutex(true)
    let agent = try TransferAgent(
        nodeID: "node", stateURL: root.appendingPathComponent("state.json"),
        transport: transport, pace: .zero,
        metrics: {
            LiveTransferMetrics(oldestLiveAgeNs: paused.withLock { $0 } ? 600_000_000 : 0)
        }
    )
    let task = Task { try await agent.synchronize(recordingID: "recording", segments: [segment]) }
    try await Task.sleep(for: .milliseconds(60))
    #expect(await transport.capturedUploads().isEmpty)
    paused.withLock { $0 = false }
    try await task.value
    #expect(await transport.capturedUploads().count == 1)
}
