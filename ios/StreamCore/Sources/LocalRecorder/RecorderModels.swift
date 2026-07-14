import Foundation
import SensorProto

public enum SegmentManifestState: String, Codable, Sendable {
    case open, sealed, uploadPartial = "upload_partial", verified, recoveryNeeded = "recovery_needed"
}

public struct SequenceRange: Codable, Sendable, Equatable {
    public var first: UInt64
    public var last: UInt64
}

public struct ChannelManifest: Codable, Sendable, Equatable {
    public var streamID: String
    public var epoch: UInt64
    public var sequenceRange: SequenceRange
    public var count: UInt64
    enum CodingKeys: String, CodingKey {
        case streamID = "stream_id", epoch, sequenceRange = "sequence_range", count
    }
}

public struct TimeRange: Codable, Sendable, Equatable {
    public var start: UInt64
    public var end: UInt64
}

public struct SegmentManifest: Codable, Sendable, Equatable {
    public var index: UInt32
    public var segmentID: String
    public var state: SegmentManifestState
    public var byteSize: UInt64
    public var sha256: String
    public var timeRange: TimeRange?
    public var channels: [ChannelManifest]
    public var calibrationVersions: [String]
    public var configVersions: [String]
    enum CodingKeys: String, CodingKey {
        case index, segmentID = "segment_id", state, byteSize = "byte_size", sha256
        case timeRange = "time_range", channels
        case calibrationVersions = "calibration_versions", configVersions = "config_versions"
    }
}

public struct SessionManifest: Codable, Sendable, Equatable {
    public var sessionID: String
    public var epochs: [UInt64]
    enum CodingKeys: String, CodingKey { case sessionID = "session_id", epochs }
}

public struct RecordingGap: Codable, Sendable, Equatable {
    public var streamID: String
    public var epoch: UInt64
    public var firstSequence: UInt64
    public var lastSequence: UInt64
    public var count: UInt64
    enum CodingKeys: String, CodingKey {
        case streamID = "stream_id", epoch
        case firstSequence = "first_sequence", lastSequence = "last_sequence", count
    }
}

public struct RecordingError: Codable, Sendable, Equatable {
    public var kind: String
    public var detail: String
    public var gap: RecordingGap?
}

public struct RecordingManifest: Codable, Sendable, Equatable {
    public var manifestSchemaVersion: UInt32 = 1
    public var recordingID: String
    public var nodeID: String
    public var sessions: [SessionManifest]
    public var appliedConfiguration: String
    public var capabilities: String
    public var clockID: String
    public var timeBasis: String = "recorder_monotonic_ns"
    public var segments: [SegmentManifest]
    public var errors: [RecordingError]
    public var complete: Bool
    enum CodingKeys: String, CodingKey {
        case manifestSchemaVersion = "manifest_schema_version"
        case recordingID = "recording_id", nodeID = "node_id", sessions
        case appliedConfiguration = "applied_configuration", capabilities
        case clockID = "clock_id", timeBasis = "time_basis", segments, errors, complete
    }
}

public struct RecorderState: Sendable, Equatable {
    public var recordingID: String
    public var active: Bool
    public var segmentIndex: UInt32
    public var incomplete: Bool
    public var detail: String

    public var protobuf: IphoneRerun_V1_RecordingState {
        var value = IphoneRerun_V1_RecordingState()
        value.recordingID = recordingID
        value.active = active
        value.segmentIndex = segmentIndex
        value.incomplete = incomplete
        value.detail = detail
        return value
    }
}

public struct RecordedSample: Sendable {
    public var streamID: String
    public var protoName: String
    public var sessionID: String
    public var epoch: UInt64
    public var sequence: UInt64
    public var isVideo: Bool
    public var keyframe: Bool
    public var data: Data
    public var ingestTimeNs: UInt64

    public init(
        streamID: String, protoName: String, sessionID: String, epoch: UInt64,
        sequence: UInt64, isVideo: Bool = false, keyframe: Bool = false,
        data: Data, ingestTimeNs: UInt64
    ) {
        self.streamID = streamID
        self.protoName = protoName
        self.sessionID = sessionID
        self.epoch = epoch
        self.sequence = sequence
        self.isVideo = isVideo
        self.keyframe = keyframe
        self.data = data
        self.ingestTimeNs = ingestTimeNs
    }

    public var byteCost: Int { data.count + 256 }
}

public struct RecorderConfiguration: Sendable {
    public var targetDurationNs: UInt64
    public var softSizeBytes: UInt64
    public var intakeBytes: Int
    public var requestKeyframe: @Sendable () -> Void

    public init(
        targetDurationNs: UInt64 = 30_000_000_000,
        softSizeBytes: UInt64 = 256 * 1024 * 1024,
        intakeBytes: Int = 16 * 1024 * 1024,
        requestKeyframe: @escaping @Sendable () -> Void = {}
    ) {
        self.targetDurationNs = targetDurationNs
        self.softSizeBytes = softSizeBytes
        self.intakeBytes = intakeBytes
        self.requestKeyframe = requestKeyframe
    }
}
