import Foundation

/// Wire protocol v1: u32 BE header length | JSON header | u32 BE payload length | payload.
/// Mirrors `iphone_rerun.protocol` on the Python side; the phone only encodes.
public enum MessageFraming {
    public static let protocolVersion = 1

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
        deviceID: String, ptsNs: Int64, keyframe: Bool, payload: Data
    ) -> Data {
        let header: [String: Any] = [
            "version": protocolVersion,
            "type": "video_sample",
            "device_id": deviceID,
            "pts_ns": ptsNs,
            "keyframe": keyframe,
            "payload_size": payload.count,
        ]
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
