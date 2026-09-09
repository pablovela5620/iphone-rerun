import CRerunBridge
import Foundation

/// Calls must be serialized by the capture owner. The bridge copies sample bytes.
public final class RerunRecording: @unchecked Sendable {
    public struct Failure: Error, CustomStringConvertible {
        public let description: String
    }
    private var handle: OpaquePointer?

    public init(filePath: URL, recordingID: String, previewURL: String? = nil) throws {
        var error = [CChar](repeating: 0, count: 1024)
        handle = filePath.path.withCString { path in
            recordingID.withCString { identifier in
                "iphone-rerun".withCString { application in
                    if let previewURL {
                        return previewURL.withCString { preview in
                            ir_open(path, application, identifier, preview, &error, error.count)
                        }
                    }
                    return ir_open(path, application, identifier, nil, &error, error.count)
                }
            }
        }
        guard handle != nil else { throw Failure(description: String(cString: error)) }
    }

    private func call(_ operation: (OpaquePointer, UnsafeMutablePointer<CChar>, Int) -> Int32) throws {
        guard let handle else { throw Failure(description: "Recording is closed") }
        var error = [CChar](repeating: 0, count: 1024)
        let status = error.withUnsafeMutableBufferPointer { operation(handle, $0.baseAddress!, $0.count) }
        guard status == 0 else { throw Failure(description: String(cString: error)) }
    }

    public func logVideo(entity: String, time: Int64, source: Int64, data: Data, keyframe: Bool) throws {
        try call { handle, error, capacity in entity.withCString { path in data.withUnsafeBytes { bytes in
            ir_log_video(handle, path, time, source, bytes.bindMemory(to: UInt8.self).baseAddress, bytes.count, keyframe ? 1 : 0, error, capacity)
        } } }
    }
    public func logDepth(entity: String, time: Int64, source: Int64, data: Data) throws {
        try call { handle, error, capacity in entity.withCString { path in data.withUnsafeBytes { bytes in
            ir_log_depth_png(handle, path, time, source, bytes.bindMemory(to: UInt8.self).baseAddress, bytes.count, error, capacity)
        } } }
    }
    public func logConfidence(entity: String, time: Int64, source: Int64, data: Data, width: UInt32, height: UInt32) throws {
        try call { handle, error, capacity in entity.withCString { path in data.withUnsafeBytes { bytes in
            ir_log_confidence(handle, path, time, source, bytes.bindMemory(to: UInt8.self).baseAddress, bytes.count, width, height, error, capacity)
        } } }
    }
    public func logTransform(entity: String, time: Int64, source: Int64, translation: [Float], quaternion: [Float]) throws {
        guard translation.count == 3, quaternion.count == 4 else { throw Failure(description: "Invalid transform dimensions") }
        try call { handle, error, capacity in entity.withCString { path in
            ir_log_transform(handle, path, time, source, translation, quaternion, error, capacity)
        } }
    }
    public func logPinhole(entity: String, time: Int64, source: Int64, fx: Float, fy: Float, cx: Float, cy: Float, width: UInt32, height: UInt32) throws {
        try call { handle, error, capacity in entity.withCString { path in
            ir_log_pinhole(handle, path, time, source, fx, fy, cx, cy, width, height, error, capacity)
        } }
    }
    public func logScalar(entity: String, time: Int64, source: Int64, value: Double) throws {
        try call { handle, error, capacity in entity.withCString { path in ir_log_scalar(handle, path, time, source, value, error, capacity) } }
    }
    public func logText(entity: String, time: Int64, source: Int64, text: String, level: String = "ERROR") throws {
        try call { handle, error, capacity in entity.withCString { path in
            text.withCString { message in level.withCString { severity in
                ir_log_text(handle, path, time, source, message, severity, error, capacity)
            } }
        } }
    }
    public func logWorld(entity: String) throws {
        try call { handle, error, capacity in entity.withCString { path in ir_log_world(handle, path, error, capacity) } }
    }
    public struct Statistics: Sendable {
        public let previewBytes: UInt64
        public let previewDropped: UInt64
        public let previewQueuedBytes: UInt64
        public let previewConnected: Bool
        public let previewDroppedVideoFrames: UInt64
        public let previewError: String?
    }
    public func statistics() -> Statistics {
        var value = IRStats()
        if let handle { ir_stats(handle, &value) }
        return Statistics(previewBytes: value.preview_bytes, previewDropped: value.preview_dropped,
                          previewQueuedBytes: value.preview_queued_bytes, previewConnected: value.preview_connected != 0, previewDroppedVideoFrames: value.preview_dropped_video_frames,
                          previewError: value.preview_error == 0 ? nil : "Preview disabled: local SDK flush timed out; archive recording continues")
    }
    public func flush() throws { try call { ir_flush($0, $1, $2) } }
    public func close() throws {
        guard let current = handle else { return }
        handle = nil
        var error = [CChar](repeating: 0, count: 1024)
        let status = ir_close(current, &error, error.count)
        guard status == 0 else { throw Failure(description: String(cString: error)) }
    }
    deinit { if let handle { ir_close(handle, nil, 0) } }
}
