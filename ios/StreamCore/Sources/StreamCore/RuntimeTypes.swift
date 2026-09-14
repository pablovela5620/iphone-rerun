import Foundation

public struct NodeTarget: Sendable, Equatable {
    public var host: String
    public var port: Int

    public init(host: String, port: Int) {
        self.host = host
        self.port = port
    }
}

public struct NodeIdentity: Sendable, Equatable {
    public var nodeID: String
    public var model: String
    public var camera: String

    public init(nodeID: String, model: String, camera: String) {
        self.nodeID = nodeID
        self.model = model
        self.camera = camera
    }
}

public enum NodeRuntimeState: Sendable, Equatable {
    case connecting
    case ready
    case streaming
    case reconnecting(delay: Double)
    case error(String)
}

public struct NodeRuntimeSnapshot: Sendable, Equatable {
    public var state: NodeRuntimeState
    public var samplesSent: UInt64
    public var drops: UInt64
    public var epoch: UInt64
    public var lastSequence: UInt64
    public var poseDrops: UInt64
    public var poseLastSequence: UInt64

    public init(
        state: NodeRuntimeState,
        samplesSent: UInt64,
        drops: UInt64,
        epoch: UInt64,
        lastSequence: UInt64,
        poseDrops: UInt64 = 0,
        poseLastSequence: UInt64 = 0
    ) {
        self.state = state
        self.samplesSent = samplesSent
        self.drops = drops
        self.epoch = epoch
        self.lastSequence = lastSequence
        self.poseDrops = poseDrops
        self.poseLastSequence = poseLastSequence
    }
}

public struct NodeRuntimeCallbacks: Sendable {
    public var onStartCapture: @Sendable () async throws -> Void
    public var onStopCapture: @Sendable () async -> Void
    public var onStateChange: @Sendable (NodeRuntimeSnapshot) -> Void
    public var onConfigurationChange: @Sendable (AppliedConfiguration) async -> Void
    public var onRequestKeyframe: @Sendable () -> Void
    public var onProvideCalibration: @Sendable () async -> [CameraCalibration]

    public init(
        onStartCapture: @escaping @Sendable () async throws -> Void = {},
        onStopCapture: @escaping @Sendable () async -> Void = {},
        onStateChange: @escaping @Sendable (NodeRuntimeSnapshot) -> Void = { _ in },
        onConfigurationChange: @escaping @Sendable (
            AppliedConfiguration
        ) async -> Void = { _ in },
        onRequestKeyframe: @escaping @Sendable () -> Void = {},
        onProvideCalibration: @escaping @Sendable () async -> [CameraCalibration] = { [] }
    ) {
        self.onStartCapture = onStartCapture
        self.onStopCapture = onStopCapture
        self.onStateChange = onStateChange
        self.onConfigurationChange = onConfigurationChange
        self.onRequestKeyframe = onRequestKeyframe
        self.onProvideCalibration = onProvideCalibration
    }
}
