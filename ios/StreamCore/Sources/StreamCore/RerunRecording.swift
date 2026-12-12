import CRerunBridge
import Foundation
import Synchronization

public final class RerunRecording: Sendable {
    public struct Failure: Error, CustomStringConvertible { public let description: String }
    private struct Box: @unchecked Sendable { var raw: OpaquePointer? }
    // Mutex serializes access across the raw C handle so close() cannot race with concurrent log calls.
    private let state: Mutex<Box>

    public init(filePath: URL, recordingID: String, port: UInt16 = 0) throws {
        var error = [CChar](repeating: 0, count: 1024)
        let raw = filePath.path.withCString { p in
            recordingID.withCString { id in "iphone-rerun".withCString { ir_open(p, $0, id, port, &error, error.count) } }
        }
        guard let raw else { throw Failure(description: String(cString: error)) }
        state = Mutex(Box(raw: raw))
    }

    private func call(_ op: (OpaquePointer, UnsafeMutablePointer<CChar>, Int) -> Int32) throws {
        try state.withLock { box in
            guard let handle = box.raw else { throw Failure(description: "Recording is closed") }
            var error = [CChar](repeating: 0, count: 1024)
            let status = error.withUnsafeMutableBufferPointer { op(handle, $0.baseAddress!, $0.count) }
            guard status == 0 else { throw Failure(description: String(cString: error)) }
        }
    }

    public func logVideo(entity: String, time: Int64, source: Int64, data: Data, keyframe: Bool) throws {
        try call { h, e, n in entity.withCString { p in data.withUnsafeBytes {
            ir_log_video(h, p, time, source, $0.bindMemory(to: UInt8.self).baseAddress, $0.count, keyframe ? 1 : 0, e, n)
        } } }
    }
    public func logDepth(entity: String, time: Int64, source: Int64, data: Data, width: UInt32, height: UInt32, stride: UInt32) throws {
        try call { h, e, n in entity.withCString { p in data.withUnsafeBytes {
            ir_log_depth(h, p, time, source, $0.bindMemory(to: UInt8.self).baseAddress, $0.count, width, height, stride, e, n)
        } } }
    }
    public func logConfidence(entity: String, time: Int64, source: Int64, data: Data, width: UInt32, height: UInt32) throws {
        try call { h, e, n in entity.withCString { p in data.withUnsafeBytes {
            ir_log_confidence(h, p, time, source, $0.bindMemory(to: UInt8.self).baseAddress, $0.count, width, height, e, n)
        } } }
    }
    public func logTransform(entity: String, time: Int64, source: Int64, translation: [Float], quaternion: [Float]) throws {
        guard translation.count == 3, quaternion.count == 4 else { throw Failure(description: "Invalid transform dimensions") }
        try call { h, e, n in entity.withCString { ir_log_transform(h, $0, time, source, translation, quaternion, e, n) } }
    }
    public func logPinhole(entity: String, time: Int64, source: Int64, _ k: CameraIntrinsics) throws {
        try call { h, e, n in entity.withCString { ir_log_pinhole(h, $0, time, source, Float(k.fx), Float(k.fy), Float(k.cx), Float(k.cy), k.width, k.height, e, n) } }
    }
    public func logScalar(entity: String, time: Int64, source: Int64, value: Double) throws {
        try call { h, e, n in entity.withCString { ir_log_scalar(h, $0, time, source, value, e, n) } }
    }
    public func logText(entity: String, time: Int64, source: Int64, text: String, level: String = "ERROR") throws {
        try call { h, e, n in entity.withCString { p in text.withCString { m in level.withCString { ir_log_text(h, p, time, source, m, $0, e, n) } } } }
    }
    public func logWorld(entity: String) throws {
        try call { h, e, n in entity.withCString { ir_log_world(h, $0, e, n) } }
    }
    public func flush() throws { try call { ir_flush($0, $1, $2) } }
    public func close() throws {
        guard let current = state.withLock({ let h = $0.raw; $0.raw = nil; return h }) else { return }
        var error = [CChar](repeating: 0, count: 1024)
        guard ir_close(current, &error, error.count) == 0 else { throw Failure(description: String(cString: error)) }
    }
    deinit { if let current = state.withLock({ let h = $0.raw; $0.raw = nil; return h }) { ir_close(current, nil, 0) } }
}
