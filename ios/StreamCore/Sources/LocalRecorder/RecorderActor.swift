import CryptoKit
import Darwin
import Foundation
import MCAP
import SensorProto
import SwiftProtobuf

// MCAPWriter is internally serialized by RecorderActor. Its async API predates
// Swift 6 Sendable annotations, so the actor provides the missing isolation.
extension MCAPWriter: @unchecked @retroactive Sendable {}

private final class FailureLatchingFileSink: IWritable, @unchecked Sendable {
    private let handle: FileHandle
    private(set) var error: Error?
    private var bytes: UInt64 = 0

    init(url: URL) throws {
        FileManager.default.createFile(atPath: url.path, contents: nil)
        handle = try FileHandle(forWritingTo: url)
    }

    deinit { try? handle.close() }

    func position() -> UInt64 { bytes }

    func write(_ data: Data) async {
        guard error == nil else { return }
        do {
            try handle.write(contentsOf: data)
            bytes += UInt64(data.count)
        } catch {
            self.error = error
        }
    }

    func synchronizeAndClose() throws {
        if let error { throw error }
        try handle.synchronize()
        if fcntl(handle.fileDescriptor, F_FULLFSYNC) == -1 {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        try handle.close()
        if let error { throw error }
    }
}

private struct OpenSegment {
    let index: UInt32
    let partialURL: URL
    let sink: FailureLatchingFileSink
    let writer: MCAPWriter
    var channels: [String: ChannelID]
    var channelStats: [String: ChannelManifest]
    var startTime: UInt64?
    var endTime: UInt64?
    var videoChannels: Set<String> = []
    var videoChannelsAwaitingKeyframe: Set<String> = []
    var rotationRequested = false
    var hardKeyframeRequested = false
}

func sha256Hex(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

public enum RecorderError: Error, CustomStringConvertible {
    case inactive
    case writer(String)
    case invalidMCAP

    public var description: String {
        switch self {
        case .inactive: "recorder is not active"
        case .writer(let detail): detail
        case .invalidMCAP: "sealed file does not contain MCAP header/footer magic"
        }
    }
}

public actor RecorderActor {
    public let recordingID: String
    public let directory: URL
    private let nodeID: String
    private let configuration: RecorderConfiguration
    private let descriptor: Data
    private var manifest: RecordingManifest
    private var open: OpenSegment?
    private var failureDetail = ""
    private var postFailureGaps: [String: RecordingGap] = [:]

    public init(
        storageRoot: URL,
        recordingID: String = UUID().uuidString.lowercased(),
        nodeID: String,
        appliedConfiguration: String = "{}",
        capabilities: String = "{}",
        clockID: String,
        configuration: RecorderConfiguration = RecorderConfiguration()
    ) throws {
        self.recordingID = recordingID
        self.nodeID = nodeID
        self.configuration = configuration
        self.descriptor = try SensorProtoResources.descriptorSet()
        directory = storageRoot.appendingPathComponent(recordingID, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let manifestURL = directory.appendingPathComponent("manifest.json")
        if FileManager.default.fileExists(atPath: manifestURL.path) {
            manifest = try Self.decodeManifest(at: manifestURL)
            try Self.freezeInterruptedPartials(directory: directory, manifest: &manifest)
            try Self.adoptOrphanedSealedFiles(directory: directory, manifest: &manifest)
        } else {
            manifest = RecordingManifest(
                recordingID: recordingID, nodeID: nodeID, sessions: [],
                appliedConfiguration: appliedConfiguration, capabilities: capabilities,
                clockID: clockID, segments: [], errors: [], complete: false
            )
        }
        try Self.writeManifest(manifest, directory: directory)
    }

    public func start() async throws {
        guard open == nil else { return }
        manifest.complete = false
        let index: UInt32
        if let maximum = manifest.segments.map(\.index).max() {
            guard maximum < UInt32.max else {
                throw RecorderError.writer("segment index exhausted")
            }
            index = maximum + 1
        } else {
            index = 0
        }
        try await openSegment(index: index)
    }

    public func record(_ sample: RecordedSample) async {
        if !failureDetail.isEmpty {
            let key = "\(sample.streamID)|\(sample.epoch)"
            if var gap = postFailureGaps[key] {
                gap.firstSequence = min(gap.firstSequence, sample.sequence)
                gap.lastSequence = max(gap.lastSequence, sample.sequence)
                gap.count += 1
                postFailureGaps[key] = gap
            } else {
                postFailureGaps[key] = RecordingGap(
                    streamID: sample.streamID, epoch: sample.epoch,
                    firstSequence: sample.sequence, lastSequence: sample.sequence, count: 1
                )
            }
            return
        }
        guard open != nil else { return }
        do {
            addSession(sample.sessionID, epoch: sample.epoch)
            if shouldRotate(before: sample) {
                try await sealCurrent()
                guard let maximum = manifest.segments.map(\.index).max(), maximum < UInt32.max else {
                    throw RecorderError.writer("segment index exhausted")
                }
                try await openSegment(index: maximum + 1)
            }
            guard var segment = open else { throw RecorderError.inactive }
            let channelKey = "\(sample.streamID)|\(sample.epoch)"
            if sample.isVideo {
                if segment.videoChannels.insert(channelKey).inserted {
                    segment.videoChannelsAwaitingKeyframe.insert(channelKey)
                }
                if sample.keyframe {
                    segment.videoChannelsAwaitingKeyframe.remove(channelKey)
                } else if segment.videoChannelsAwaitingKeyframe.contains(channelKey) {
                    open = segment
                    recordGap(
                        for: sample,
                        detail: "dependent video frame arrived before this channel's first keyframe"
                    )
                    configuration.requestKeyframe()
                    return
                }
            }
            let channel = try await channel(for: sample, key: channelKey, in: &segment)
            await segment.writer.addMessage(Message(
                channelID: channel,
                sequence: UInt32(truncatingIfNeeded: sample.sequence),
                logTime: sample.ingestTimeNs,
                publishTime: sample.ingestTimeNs,
                data: sample.data
            ))
            try checkSink(segment.sink)
            updateStats(sample, key: channelKey, segment: &segment)
            open = segment
            if rotationTrigger(segment), !segment.rotationRequested {
                open?.rotationRequested = true
                configuration.requestKeyframe()
            } else if hardRotationTrigger(segment), !segment.hardKeyframeRequested {
                open?.hardKeyframeRequested = true
                configuration.requestKeyframe()
            }
        } catch {
            latchFailure(error, sample: sample)
        }
    }

    public func recordOverflow(_ samples: [RecordedSample]) {
        guard !samples.isEmpty else { return }
        failureDetail = "recorder intake exceeded \(configuration.intakeBytes) bytes"
        let grouped = Dictionary(grouping: samples) { "\($0.streamID)|\($0.epoch)" }
        for values in grouped.values {
            let ordered = values.sorted { $0.sequence < $1.sequence }
            manifest.errors.append(RecordingError(
                kind: "intake_overflow", detail: failureDetail,
                gap: RecordingGap(
                    streamID: ordered[0].streamID, epoch: ordered[0].epoch,
                    firstSequence: ordered[0].sequence, lastSequence: ordered.last!.sequence,
                    count: UInt64(ordered.count)
                )
            ))
        }
        try? writeManifest()
    }

    public func finish() async {
        if open != nil {
            do {
                try await sealCurrent()
            } catch {
                latchFailure(error, sample: nil)
            }
        }
        for gap in postFailureGaps.values.sorted(by: {
            ($0.streamID, $0.epoch) < ($1.streamID, $1.epoch)
        }) {
            manifest.errors.append(RecordingError(
                kind: "post_failure_drop", detail: failureDetail, gap: gap
            ))
        }
        postFailureGaps.removeAll()
        manifest.complete = failureDetail.isEmpty
        try? writeManifest()
    }

    public func state() -> RecorderState {
        RecorderState(
            recordingID: recordingID,
            active: open != nil && failureDetail.isEmpty,
            segmentIndex: open?.index ?? manifest.segments.last?.index ?? 0,
            incomplete: !failureDetail.isEmpty || manifest.errors.contains { $0.gap != nil },
            detail: failureDetail
        )
    }

    public func currentManifest() -> RecordingManifest { manifest }

    private func openSegment(index: UInt32) async throws {
        let id = String(format: "segment-%06d", index)
        let partial = directory.appendingPathComponent("\(id).mcap.partial")
        let sink = try FailureLatchingFileSink(url: partial)
        let writer = MCAPWriter(sink, .init(useChunks: true, chunkSize: 1024 * 1024, compressChunk: nil))
        await writer.start(library: "iphone-rerun-v4", profile: "protobuf")
        await writer.addMetadata(Metadata(name: "time_basis", metadata: [
            "log_time": "recorder_monotonic_ns", "clock_id": manifest.clockID,
        ]))
        await writer.addMetadata(Metadata(name: "recording", metadata: [
            "recording_id": recordingID,
            "applied_configuration": manifest.appliedConfiguration,
            "capabilities": manifest.capabilities,
        ]))
        try checkSink(sink)
        open = OpenSegment(
            index: index, partialURL: partial, sink: sink, writer: writer,
            channels: [:], channelStats: [:]
        )
        manifest.segments.append(SegmentManifest(
            index: index, segmentID: id, state: .open, byteSize: 0, sha256: "",
            timeRange: nil, channels: [], calibrationVersions: [], configVersions: []
        ))
        try writeManifest()
    }

    private func channel(
        for sample: RecordedSample, key: String, in segment: inout OpenSegment
    ) async throws -> ChannelID {
        if let existing = segment.channels[key] { return existing }
        let schema = await segment.writer.addSchema(name: sample.protoName, encoding: "protobuf", data: descriptor)
        let channel = await segment.writer.addChannel(
            schemaID: schema, topic: sample.streamID, messageEncoding: "protobuf",
            metadata: ["epoch": String(sample.epoch)]
        )
        try checkSink(segment.sink)
        segment.channels[key] = channel
        return channel
    }

    private func updateStats(_ sample: RecordedSample, key: String, segment: inout OpenSegment) {
        if var stats = segment.channelStats[key] {
            stats.sequenceRange.last = sample.sequence
            stats.count += 1
            segment.channelStats[key] = stats
        } else {
            segment.channelStats[key] = ChannelManifest(
                streamID: sample.streamID, epoch: sample.epoch,
                sequenceRange: SequenceRange(first: sample.sequence, last: sample.sequence), count: 1
            )
        }
        segment.startTime = min(segment.startTime ?? sample.ingestTimeNs, sample.ingestTimeNs)
        segment.endTime = max(segment.endTime ?? sample.ingestTimeNs, sample.ingestTimeNs)
    }

    private func rotationTrigger(_ segment: OpenSegment) -> Bool {
        let duration = (segment.endTime ?? 0) - (segment.startTime ?? 0)
        return duration >= configuration.targetDurationNs || segment.sink.position() >= configuration.softSizeBytes
    }

    private func hardRotationTrigger(_ segment: OpenSegment) -> Bool {
        let duration = (segment.endTime ?? 0) - (segment.startTime ?? 0)
        return duration >= configuration.targetDurationNs * 2
    }

    private func shouldRotate(before sample: RecordedSample) -> Bool {
        guard let segment = open, !segment.videoChannels.isEmpty,
              sample.isVideo, sample.keyframe else { return false }
        return segment.rotationRequested || rotationTrigger(segment)
    }

    private func sealCurrent() async throws {
        guard let segment = open else { return }
        await segment.writer.end()
        try checkSink(segment.sink)
        try segment.sink.synchronizeAndClose()
        let data = try Data(contentsOf: segment.partialURL, options: .mappedIfSafe)
        guard data.starts(with: mcapMagic), data.suffix(mcapMagic.count) == mcapMagic else {
            throw RecorderError.invalidMCAP
        }
        let digest = sha256Hex(data)
        let sealedURL = directory.appendingPathComponent(String(format: "segment-%06d.mcap", segment.index))
        try FileManager.default.moveItem(at: segment.partialURL, to: sealedURL)
        guard let position = manifest.segments.firstIndex(where: { $0.index == segment.index }) else { return }
        manifest.segments[position].state = .sealed
        manifest.segments[position].byteSize = UInt64(data.count)
        manifest.segments[position].sha256 = digest
        manifest.segments[position].channels = segment.channelStats.values.sorted { $0.streamID < $1.streamID }
        if let start = segment.startTime, let end = segment.endTime {
            manifest.segments[position].timeRange = TimeRange(start: start, end: end)
        }
        open = nil
        try writeManifest()
    }

    private func addSession(_ sessionID: String, epoch: UInt64) {
        if let index = manifest.sessions.firstIndex(where: { $0.sessionID == sessionID }) {
            if !manifest.sessions[index].epochs.contains(epoch) { manifest.sessions[index].epochs.append(epoch) }
        } else {
            manifest.sessions.append(SessionManifest(sessionID: sessionID, epochs: [epoch]))
        }
    }

    private func recordGap(for sample: RecordedSample, detail: String) {
        manifest.errors.append(RecordingError(
            kind: "awaiting_keyframe", detail: detail,
            gap: RecordingGap(streamID: sample.streamID, epoch: sample.epoch,
                              firstSequence: sample.sequence, lastSequence: sample.sequence, count: 1)
        ))
        // Gate gaps are authoritative data loss. Persist each one before
        // returning so a crash cannot erase the evidence.
        try? writeManifest()
    }

    private func latchFailure(_ error: Error, sample: RecordedSample?) {
        guard failureDetail.isEmpty else { return }
        failureDetail = String(describing: error)
        manifest.errors.append(RecordingError(kind: "writer_failure", detail: failureDetail, gap: sample.map {
            RecordingGap(streamID: $0.streamID, epoch: $0.epoch,
                         firstSequence: $0.sequence, lastSequence: $0.sequence, count: 1)
        }))
        try? writeManifest()
    }

    private func checkSink(_ sink: FailureLatchingFileSink) throws {
        if let error = sink.error { throw RecorderError.writer(String(describing: error)) }
    }

    private func writeManifest() throws {
        try Self.writeManifest(manifest, directory: directory)
    }

    private static func writeManifest(_ manifest: RecordingManifest, directory: URL) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let data = try encoder.encode(manifest)
        let destination = directory.appendingPathComponent("manifest.json")
        let temporary = directory.appendingPathComponent("manifest.json.tmp")
        try? FileManager.default.removeItem(at: temporary)
        guard FileManager.default.createFile(atPath: temporary.path, contents: nil) else {
            throw RecorderError.writer("could not create manifest temporary file")
        }
        let handle = try FileHandle(forWritingTo: temporary)
        do {
            try handle.write(contentsOf: data)
            try handle.synchronize()
            if fcntl(handle.fileDescriptor, F_FULLFSYNC) == -1 {
                throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
            }
            try handle.close()
        } catch {
            try? handle.close()
            throw error
        }
        if rename(temporary.path, destination.path) != 0 {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        let directoryDescriptor = Darwin.open(directory.path, O_RDONLY)
        guard directoryDescriptor >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        defer { Darwin.close(directoryDescriptor) }
        if fsync(directoryDescriptor) == -1 {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
    }

    private static func decodeManifest(at url: URL) throws -> RecordingManifest {
        let decoder = JSONDecoder()
        return try decoder.decode(RecordingManifest.self, from: Data(contentsOf: url))
    }

    private static func freezeInterruptedPartials(directory: URL, manifest: inout RecordingManifest) throws {
        for url in try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
        where url.lastPathComponent.hasSuffix(".mcap.partial") {
            let frozen = url.deletingPathExtension().appendingPathExtension("recovery")
            try FileManager.default.moveItem(at: url, to: frozen)
            if let index = manifest.segments.firstIndex(where: { url.lastPathComponent.contains($0.segmentID) }) {
                let contents = try Data(contentsOf: frozen)
                manifest.segments[index].state = .recoveryNeeded
                manifest.segments[index].byteSize = UInt64(contents.count)
                manifest.segments[index].sha256 = sha256Hex(contents)
            }
            manifest.errors.append(RecordingError(
                kind: "interrupted_partial", detail: frozen.lastPathComponent, gap: nil
            ))
        }
    }

    private static func adoptOrphanedSealedFiles(
        directory: URL, manifest: inout RecordingManifest
    ) throws {
        for index in manifest.segments.indices where manifest.segments[index].state == .open {
            let sealed = directory.appendingPathComponent("\(manifest.segments[index].segmentID).mcap")
            guard FileManager.default.fileExists(atPath: sealed.path) else { continue }
            let contents = try Data(contentsOf: sealed, options: .mappedIfSafe)
            manifest.segments[index].state = .sealed
            manifest.segments[index].byteSize = UInt64(contents.count)
            manifest.segments[index].sha256 = sha256Hex(contents)
        }
    }
}
