import Foundation
import Synchronization
import simd

struct CaptureStats: Sendable { var samples: UInt64 = 0, archiveBytes: UInt64 = 0, error = "" }

/// Serializes the Rerun bridge; the SDK owns the file and live gRPC sinks.
final class CaptureWriter: Sendable {
    private struct State {
        var recording: RerunRecording?
        var file: URL?
        var clock = CaptureClock()
        var confidence = false
        var stats = CaptureStats()
        var calibrations: [String: CameraIntrinsics] = [:]
        var lastLoggedError = ""
        var loggedDepthIntrinsics: CameraIntrinsics?
    }
    private let state = Mutex(State())
    private let nodeID: String
    private var world: String { "\(nodeID)/world" }

    init(nodeID: String) { self.nodeID = nodeID }
    func setClock(_ clock: CaptureClock) { state.withLock { $0.clock = clock } }

    func open(file: URL, recordingID: String, port: UInt16, confidence: Bool) throws {
        try state.withLock { s in
            guard s.recording == nil else { throw RuntimeError("capture already active") }
            s.loggedDepthIntrinsics = nil; s.lastLoggedError = ""
            s.stats = CaptureStats(); s.calibrations = [:]; s.confidence = confidence; s.file = file
            let rec = try RerunRecording(filePath: file, recordingID: recordingID, port: port)
            try rec.logWorld(entity: world)
            s.recording = rec
        }
    }

    func close() throws {
        try state.withLock { s in
            let rec = s.recording; s.recording = nil
            try rec?.close()
            if !s.stats.error.isEmpty { throw RuntimeError(s.stats.error) }
        }
    }

    func snapshot() -> CaptureStats {
        state.withLock { s in
            if let file = s.file, let size = (try? FileManager.default.attributesOfItem(atPath: file.path))?[.size] as? NSNumber {
                s.stats.archiveBytes = size.uint64Value
            }
            return s.stats
        }
    }

    func recordStatistics() {
        let stats = snapshot(), source = NodeClock.nowNanoseconds()
        state.withLock { s in
            if !stats.error.isEmpty, stats.error != s.lastLoggedError, let rec = s.recording {
                // Storage failures may reject the diagnostic itself; ignore write error here.
                try? rec.logText(entity: "\(nodeID)/recording_statistics/errors", time: s.clock.map(source), source: source, text: stats.error)
                s.lastLoggedError = stats.error
            }
        }
        write(source) { rec, t, s in
            try rec.logScalar(entity: "\(nodeID)/recording_statistics/archive_bytes", time: t, source: source, value: Double(stats.archiveBytes))
            try rec.logScalar(entity: "\(nodeID)/recording_statistics/clock_uncertainty_ms", time: t, source: source, value: Double(s.clock.uncertainty_ns) / 1e6)
        }
    }

    private func write(_ source: Int64, _ body: (RerunRecording, Int64, inout State) throws -> Void) {
        state.withLock { s in
            guard let rec = s.recording, s.stats.error.isEmpty else { return }
            do { try body(rec, s.clock.map(source), &s); s.stats.samples += 1 }
            catch { s.stats.error = String(describing: error) }
        }
    }

    func video(camera: String, source: Int64, data: Data, keyframe: Bool) {
        write(source) { rec, t, _ in try rec.logVideo(entity: "\(world)/rig/\(camera)/image", time: t, source: source, data: data, keyframe: keyframe) }
    }

    func arkit(source: Int64, data: Data, keyframe: Bool, world pose: WorldPose, depth: ArkitDepthFrame?) {
        write(source) { rec, t, s in
            let cam = "\(world)/camera", q = pose.rotation.vector
            try rec.logTransform(entity: cam, time: t, source: source,
                                 translation: [pose.translation.x, pose.translation.y, pose.translation.z], quaternion: [q.x, q.y, q.z, q.w])
            if s.calibrations[cam + "/pinhole"] != pose.intrinsics {
                try rec.logPinhole(entity: cam + "/pinhole", time: t, source: source, pose.intrinsics)
                s.calibrations[cam + "/pinhole"] = pose.intrinsics
            }
            try rec.logVideo(entity: cam + "/pinhole/video", time: t, source: source, data: data, keyframe: keyframe)
            if let depth {
                guard let k = pose.intrinsics.scaled(width: depth.width, height: depth.height) else { throw RuntimeError("invalid ARKit camera calibration") }
                if s.calibrations[cam + "/pinhole_lowres"] != k {
                    try rec.logPinhole(entity: cam + "/pinhole_lowres", time: t, source: source, k)
                    s.calibrations[cam + "/pinhole_lowres"] = k
                }
                try rec.logDepth(entity: cam + "/pinhole_lowres/depth", time: t, source: source, data: depth.depthMillimetersLE, width: depth.width, height: depth.height, stride: depth.width * 2)
                if s.confidence, let conf = depth.confidence {
                    try rec.logConfidence(entity: cam + "/pinhole_lowres/confidence", time: t, source: source, data: conf, width: depth.width, height: depth.height)
                }
            }
        }
    }

    func depth(source: Int64, packed: PackedDepthBuffer) {
        write(source) { rec, t, s in
            let path = "\(world)/rig/depth"
            if let k = s.calibrations[path]?.scaled(width: UInt32(packed.width), height: UInt32(packed.height)), s.loggedDepthIntrinsics != k {
                try rec.logPinhole(entity: path, time: t, source: source, k)
                s.loggedDepthIntrinsics = k
            }
            try rec.logDepth(entity: "\(path)/image", time: t, source: source, data: packed.data, width: UInt32(packed.width), height: UInt32(packed.height), stride: UInt32(packed.rowStrideBytes))
        }
    }

    func imu(source: Int64, accel: (Double, Double, Double), gyro: (Double, Double, Double)) {
        write(source) { rec, t, _ in
            for (name, v) in zip(["accel_x", "accel_y", "accel_z", "gyro_x", "gyro_y", "gyro_z"], [accel.0, accel.1, accel.2, gyro.0, gyro.1, gyro.2]) {
                try rec.logScalar(entity: "\(world)/imu/\(name)", time: t, source: source, value: v)
            }
        }
    }

    func attitude(source: Int64, quaternion q: simd_quatf) {
        write(source) { rec, t, _ in
            let mapped = (simd_quatf(angle: -.pi / 2, axis: SIMD3(1, 0, 0)) * q * simd_quatf(angle: -.pi / 2, axis: SIMD3(0, 0, 1))).vector
            try rec.logTransform(entity: "\(world)/rig", time: t, source: source, translation: [0, 0, 0], quaternion: [mapped.x, mapped.y, mapped.z, mapped.w])
        }
    }

    func calibrate(_ values: [CameraCalibration]) {
        let source = NodeClock.nowNanoseconds()
        write(source) { rec, t, s in
            for c in values {
                let path = "\(world)/rig/\(c.name)"
                if c.name == "depth" { s.loggedDepthIntrinsics = nil } else { try rec.logPinhole(entity: path, time: t, source: source, c.intrinsics) }
                s.calibrations[path] = c.intrinsics
                if let m = c.parentFromCamera, m.count == 16 {
                    let mat = simd_float4x4(columns: (SIMD4(m[0], m[1], m[2], m[3]), SIMD4(m[4], m[5], m[6], m[7]), SIMD4(m[8], m[9], m[10], m[11]), SIMD4(m[12], m[13], m[14], m[15])))
                    let q = simd_quatf(mat).vector
                    try rec.logTransform(entity: path, time: t, source: source, translation: [m[12], m[13], m[14]], quaternion: [q.x, q.y, q.z, q.w])
                }
            }
        }
    }
}
