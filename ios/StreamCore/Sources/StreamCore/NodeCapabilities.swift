import SensorProto

public struct NodeStreamCapability: Sendable, Equatable {
    public var streamID: String
    public var supported: Bool
    public var detail: String

    public init(streamID: String, supported: Bool, detail: String = "") {
        self.streamID = streamID
        self.supported = supported
        self.detail = detail
    }
}

public struct NodeCapabilities: Sendable, Equatable {
    public var streams: [NodeStreamCapability]

    public init(streams: [NodeStreamCapability]) {
        self.streams = streams
    }

    public func capability(for streamID: String) -> NodeStreamCapability? {
        streams.first { $0.streamID == streamID }
    }

    /// The advertised video stream's id; a node streams exactly one video,
    /// named for the camera that actually captures it.
    public var videoStreamID: String {
        streams.first { $0.streamID.hasPrefix("video/") }?.streamID
            ?? NodeRuntimeStream.videoUltraWide
    }

    var protobuf: IphoneRerun_V1_NodeCapabilities {
        var result = IphoneRerun_V1_NodeCapabilities()
        result.streams = streams.map { capability in
            var stream = IphoneRerun_V1_StreamCapability()
            stream.streamID = capability.streamID
            stream.supported = capability.supported
            stream.detail = capability.detail
            return stream
        }
        return result
    }

    func initialAppliedConfiguration() -> IphoneRerun_V1_AppliedConfiguration {
        var configuration = IphoneRerun_V1_AppliedConfiguration()
        configuration.streams = streams.map { capability in
            var applied = IphoneRerun_V1_AppliedStreamConfig()
            applied.streamID = capability.streamID
            applied.supported = capability.supported
            applied.detail = capability.detail
            applied.enabled = capability.supported
                && capability.streamID != NodeRuntimeStream.depth
                && capability.streamID != NodeRuntimeStream.confidence
            return applied
        }
        return configuration
    }
}

public enum NodeRuntimeStream {
    public static let videoUltraWide = "video/ultrawide"
    public static let videoWide = "video/wide"
    public static let pose = "pose/arkit"
    public static let imu = "imu/motion"
    public static let depth = "depth/arkit"
    public static let confidence = "confidence/arkit"
}
