import Foundation

/// ARKit camera pose and calibration attached to one video sample.
/// Mirrors the optional `arkit` header object in `iphone_rerun.protocol`.
public struct ArkitPoseHeader: Equatable, Sendable {
    /// Camera translation in the ARKit world frame, meters.
    public var translation: SIMD3<Float>
    /// World-from-camera rotation quaternion components in xyzw order.
    public var quaternionXYZW: SIMD4<Float>
    /// Pinhole intrinsics fx, fy, cx, cy in pixels.
    public var intrinsics: SIMD4<Float>
    /// Capture resolution width and height in pixels.
    public var resolutionWH: SIMD2<Int>

    public init(
        translation: SIMD3<Float>,
        quaternionXYZW: SIMD4<Float>,
        intrinsics: SIMD4<Float>,
        resolutionWH: SIMD2<Int>
    ) {
        self.translation = translation
        self.quaternionXYZW = quaternionXYZW
        self.intrinsics = intrinsics
        self.resolutionWH = resolutionWH
    }

    var jsonObject: [String: Any] {
        [
            "t": [translation.x, translation.y, translation.z],
            "q": [quaternionXYZW.x, quaternionXYZW.y, quaternionXYZW.z, quaternionXYZW.w],
            "k": [intrinsics.x, intrinsics.y, intrinsics.z, intrinsics.w],
            "res": [resolutionWH.x, resolutionWH.y],
        ]
    }
}

/// Wire protocol v1: u32 BE header length | JSON header | u32 BE payload length | payload.
/// Mirrors `iphone_rerun.protocol` on the Python side; the phone only encodes.
public enum MessageFraming {
    public static let protocolVersion = 1
    /// Bonjour service type the coordinator advertises; mirrored by
    /// `iphone_rerun.discovery.SERVICE_TYPE` and the Info.plist entry.
    public static let bonjourServiceType = "_iphone-rerun._tcp"

    public static func encodeHello(deviceID: String, model: String? = nil, camera: String? = nil) -> Data {
        var header: [String: Any] = [
            "version": protocolVersion,
            "type": "hello",
            "device_id": deviceID,
            "payload_size": 0,
        ]
        if let model { header["model"] = model }
        if let camera { header["camera"] = camera }
        return frame(header: header, payload: Data())
    }

    public static func encodeVideoSample(
        deviceID: String, ptsNs: Int64, keyframe: Bool, payload: Data,
        arkit: ArkitPoseHeader? = nil
    ) -> Data {
        var header: [String: Any] = [
            "version": protocolVersion,
            "type": "video_sample",
            "device_id": deviceID,
            "pts_ns": ptsNs,
            "keyframe": keyframe,
            "payload_size": payload.count,
        ]
        if let arkit { header["arkit"] = arkit.jsonObject }
        return frame(header: header, payload: payload)
    }

    private static func frame(header: [String: Any], payload: Data) -> Data {
        // JSONSerialization never fails for a [String: Any] of plain JSON values.
        let headerBytes = try! JSONSerialization.data(withJSONObject: header)
        var out = Data(capacity: 8 + headerBytes.count + payload.count)
        out.append(bigEndianU32(headerBytes.count))
        out.append(headerBytes)
        out.append(bigEndianU32(payload.count))
        out.append(payload)
        return out
    }

    private static func bigEndianU32(_ value: Int) -> Data {
        var be = UInt32(value).bigEndian
        return Data(bytes: &be, count: 4)
    }
}
