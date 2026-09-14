import Foundation

public struct CameraIntrinsics: Sendable, Equatable {
    public var fx = 0.0, fy = 0.0, cx = 0.0, cy = 0.0
    public var width: UInt32 = 0, height: UInt32 = 0
    public init() {}
    public func scaled(width: UInt32, height: UInt32) -> CameraIntrinsics? {
        guard self.width > 0, self.height > 0, width > 0, height > 0 else { return nil }
        var result = self
        let sx = Double(width) / Double(self.width), sy = Double(height) / Double(self.height)
        result.fx *= sx; result.cx *= sx; result.fy *= sy; result.cy *= sy
        result.width = width; result.height = height
        return result
    }
}
public struct CalibrationMatrix: Sendable, Equatable {
    public var values: [Float] = []
    public init() {}
}
public struct CameraCalibration: Sendable, Equatable {
    public var streamID = "", parentStreamID = ""
    public var intrinsics = CameraIntrinsics()
    public var parentFromCamera = CalibrationMatrix()
    public var calibrationID: UInt32 = 0
    public init() {}
}
public struct DeviceAttitude: Sendable, Equatable {
    public var quaternionX = 0.0, quaternionY = 0.0, quaternionZ = 0.0, quaternionW = 1.0
    public init() {}
}
public struct WorldPose: Sendable, Equatable {
    public var translationX = 0.0, translationY = 0.0, translationZ = 0.0
    public var quaternionX = 0.0, quaternionY = 0.0, quaternionZ = 0.0, quaternionW = 1.0
    public var intrinsics = CameraIntrinsics()
    public init() {}
}
public struct AppliedConfiguration: Sendable {
    public var enabled: Set<String>
    public init(enabled: Set<String>) { self.enabled = enabled }
    public func streamEnabled(_ streamID: String) -> Bool { enabled.contains(streamID) }
}

/// Same affine mapping as the coordinator, retaining original device timestamps.
public struct CaptureClock: Codable, Sendable {
    public var offset_ns: Int64 = 0
    public var drift_ppm: Double = 0
    public var anchor_coordinator_ns: Int64 = 0
    public var uncertainty_ns: Int64 = 0
    public init() {}
    public func map(_ source: Int64) -> Int64 {
        let projected = source + offset_ns
        return projected + Int64((drift_ppm * 1e-6 * Double(projected - anchor_coordinator_ns)).rounded(.toNearestOrEven))
    }
}
