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

    public static func captureMode(
        camera: String,
        videoStreamIDs: [String],
        supportsImu: Bool,
        supportsMotionAttitude: Bool,
        supportsArkitDepth: Bool,
        supportsLidarDepth: Bool
    ) -> NodeCapabilities {
        let isArkit = camera == "arkit-rgb"
        var streams = videoStreamIDs.map {
            NodeStreamCapability(streamID: $0, supported: true)
        }
        streams.append(NodeStreamCapability(
            streamID: isArkit ? NodeRuntimeStream.pose : NodeRuntimeStream.poseMotion,
            supported: isArkit || supportsMotionAttitude,
            detail: isArkit || supportsMotionAttitude ? "" : "device motion unavailable"
        ))
        streams.append(NodeStreamCapability(
            streamID: NodeRuntimeStream.imu,
            supported: supportsImu,
            detail: supportsImu ? "" : "accelerometer or gyroscope unavailable"
        ))
        streams.append(NodeStreamCapability(
            streamID: NodeRuntimeStream.depth,
            supported: isArkit && supportsArkitDepth,
            detail: isArkit && supportsArkitDepth ? "" : "no LiDAR/sceneDepth on this device"
        ))
        streams.append(NodeStreamCapability(
            streamID: NodeRuntimeStream.confidence,
            supported: isArkit && supportsArkitDepth,
            detail: isArkit && supportsArkitDepth ? "" : "no LiDAR/sceneDepth on this device"
        ))
        if !isArkit, supportsLidarDepth {
            streams.append(NodeStreamCapability(streamID: NodeRuntimeStream.depthLidar, supported: true))
        }
        return NodeCapabilities(streams: streams)
    }

    /// All advertised video stream ids, in capability order. The first is the
    /// primary stream used by capture modes that associate video with ARKit.
    public var videoStreamIDs: [String] {
        streams.compactMap { capability in
            capability.streamID.hasPrefix(NodeRuntimeStream.videoPrefix)
                ? capability.streamID : nil
        }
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
                && !capability.streamID.hasPrefix(NodeRuntimeStream.depthPrefix)
                && capability.streamID != NodeRuntimeStream.confidence
            return applied
        }
        return configuration
    }
}

public enum NodeRuntimeStream {
    public static let videoPrefix = "video/"
    public static let videoUltraWide = "video/ultrawide"
    public static let videoWide = "video/wide"
    public static let pose = "pose/arkit"
    public static let poseMotion = "pose/motion"
    public static let posePrefix = "pose/"
    public static let imu = "imu/motion"
    public static let depthPrefix = "depth/"
    public static let depth = "depth/arkit"
    public static let depthLidar = "depth/lidar"
    public static let confidence = "confidence/arkit"

    public static func calibrationStreamID(forVideo id: String) -> String {
        precondition(id.hasPrefix(videoPrefix))
        return "calibration/" + id.dropFirst(videoPrefix.count)
    }

    public static func calibrationStreamID(for streamID: String) -> String {
        if streamID.hasPrefix(videoPrefix) {
            return calibrationStreamID(forVideo: streamID)
        }
        precondition(streamID.hasPrefix(depthPrefix))
        return "calibration/" + streamID.dropFirst(depthPrefix.count)
    }
}
