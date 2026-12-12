import Darwin
import Foundation
import simd

public enum NodeClock {
    public static let clockDomainID = "mach_absolute"
    // Matches AVFoundation CMSampleBuffer presentation timestamp domain.
    public static func nowNanoseconds() -> Int64 { Int64(clock_gettime_nsec_np(CLOCK_UPTIME_RAW)) }
}

public struct CameraIntrinsics: Sendable, Equatable {
    public var fx = 0.0, fy = 0.0, cx = 0.0, cy = 0.0
    public var width: UInt32 = 0, height: UInt32 = 0
    public init(fx: Double = 0, fy: Double = 0, cx: Double = 0, cy: Double = 0, width: UInt32 = 0, height: UInt32 = 0) {
        self.fx = fx; self.fy = fy; self.cx = cx; self.cy = cy; self.width = width; self.height = height
    }
    public init(matrix: simd_float3x3, width: UInt32, height: UInt32) {
        self.init(fx: Double(matrix.columns.0.x), fy: Double(matrix.columns.1.y),
                  cx: Double(matrix.columns.2.x), cy: Double(matrix.columns.2.y), width: width, height: height)
    }
    public func scaled(width: UInt32, height: UInt32) -> CameraIntrinsics? {
        guard self.width > 0, self.height > 0, width > 0, height > 0 else { return nil }
        let sx = Double(width) / Double(self.width), sy = Double(height) / Double(self.height)
        return CameraIntrinsics(fx: fx * sx, fy: fy * sy, cx: cx * sx, cy: cy * sy, width: width, height: height)
    }
}

public struct CameraCalibration: Sendable, Equatable {
    public var name: String
    public var intrinsics: CameraIntrinsics
    public var parentFromCamera: [Float]?
    public init(name: String, intrinsics: CameraIntrinsics, parentFromCamera: [Float]? = nil) {
        self.name = name; self.intrinsics = intrinsics; self.parentFromCamera = parentFromCamera
    }
}

public struct WorldPose: Sendable, Equatable {
    public var translation: SIMD3<Float>
    public var rotation: simd_quatf
    public var intrinsics: CameraIntrinsics
    public init(transform: simd_float4x4, intrinsics: simd_float3x3, width: UInt32, height: UInt32) {
        translation = SIMD3(transform.columns.3.x, transform.columns.3.y, transform.columns.3.z)
        rotation = simd_quatf(transform)
        self.intrinsics = CameraIntrinsics(matrix: intrinsics, width: width, height: height)
    }
}

public struct PackedDepthBuffer: Sendable, Equatable {
    public let width: Int, height: Int, rowStrideBytes: Int, data: Data
    public init(width: Int, height: Int, rowStrideBytes: Int, data: Data) {
        precondition(width >= 0 && height >= 0 && rowStrideBytes >= width * 2 && data.count >= rowStrideBytes * height)
        self.width = width; self.height = height; self.rowStrideBytes = rowStrideBytes; self.data = data
    }
}

public struct ArkitDepthFrame: Sendable, Equatable {
    public let width: UInt32, height: UInt32, depthMillimetersLE: Data, confidence: Data?
    public init(width: UInt32, height: UInt32, depthMillimetersLE: Data, confidence: Data? = nil) {
        precondition(depthMillimetersLE.count == Int(width * height) * 2)
        precondition(confidence == nil || confidence?.count == Int(width * height))
        self.width = width; self.height = height; self.depthMillimetersLE = depthMillimetersLE; self.confidence = confidence
    }
}

public struct CaptureClock: Codable, Sendable {
    public var offset_ns: Int64 = 0, drift_ppm: Double = 0, anchor_coordinator_ns: Int64 = 0, uncertainty_ns: Int64 = 0
    public init() {}
    public func map(_ source: Int64) -> Int64 {
        let projected = source + offset_ns
        return projected + Int64((drift_ppm * 1e-6 * Double(projected - anchor_coordinator_ns)).rounded(.toNearestOrEven))
    }
}

public struct NodeIdentity: Sendable, Equatable {
    public var nodeID: String, model: String, camera: String, hasDepth: Bool
    public init(nodeID: String, model: String, camera: String, hasDepth: Bool) {
        self.nodeID = nodeID; self.model = model; self.camera = camera; self.hasDepth = hasDepth
    }
}

public enum NodeRuntimeState: Sendable, Equatable {
    case connecting, ready, streaming, reconnecting(delay: Double), error(String)
}

public struct NodeRuntimeCallbacks: Sendable {
    public var onStartCapture: @Sendable () async throws -> Void
    public var onStopCapture: @Sendable () async -> Void
    public var onStateChange: @Sendable (NodeRuntimeState, UInt64) -> Void
    public var onRequestKeyframe: @Sendable () -> Void
    public var onProvideCalibration: @Sendable () async -> [CameraCalibration]
    public init(
        onStartCapture: @escaping @Sendable () async throws -> Void = {},
        onStopCapture: @escaping @Sendable () async -> Void = {},
        onStateChange: @escaping @Sendable (NodeRuntimeState, UInt64) -> Void = { _, _ in },
        onRequestKeyframe: @escaping @Sendable () -> Void = {},
        onProvideCalibration: @escaping @Sendable () async -> [CameraCalibration] = { [] }
    ) {
        self.onStartCapture = onStartCapture; self.onStopCapture = onStopCapture
        self.onStateChange = onStateChange; self.onRequestKeyframe = onRequestKeyframe
        self.onProvideCalibration = onProvideCalibration
    }
}

struct RuntimeError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}
