import Foundation
import Synchronization
import simd

struct CaptureStats: Sendable {
    var samples: UInt64 = 0
    var previewBytes: UInt64 = 0
    var droppedBytes: UInt64 = 0
    var droppedFrames: UInt64 = 0
    var archiveBytes: UInt64 = 0
    var previewError = ""
    var error = ""
}
/// Serializes the Rerun API; the SDK owns the archive writer and isolated preview worker.
final class CaptureWriter: Sendable {
    private struct State {
        var recording: RerunRecording?
        var file: URL?
        var clock = CaptureClock()
        var confidence = false
        var stats = CaptureStats()
        var calibrations: [String: CameraIntrinsics] = [:]
        var lastStatisticsTime: Int64 = 0
        var lastPreviewBytes: UInt64 = 0
        var lastLoggedError = ""
        var loggedDepthIntrinsics: CameraIntrinsics?
    }
    private let state = Mutex(State())
    private let prefix: String
    init(nodeID: String) { prefix = "\(nodeID)/world" }
    func setClock(_ clock: CaptureClock) { state.withLock { $0.clock = clock } }
    func open(file: URL, recordingID: String, previewURL: String?, confidence: Bool) throws {
        try state.withLock { value in
            guard value.recording == nil else { throw RuntimeError("capture already active") }
            value.loggedDepthIntrinsics = nil
            value.lastLoggedError = ""
            value.lastStatisticsTime = 0; value.lastPreviewBytes = 0
            value.stats = CaptureStats(); value.calibrations = [:]; value.confidence = confidence; value.file = file
            let recording = try RerunRecording(filePath:file, recordingID:recordingID, previewURL:previewURL)
            try recording.logWorld(entity:prefix)
            value.recording = recording
        }
    }
    func close() throws {
        try state.withLock { value in
            let recording = value.recording; value.recording = nil
            try recording?.close()
            if !value.stats.error.isEmpty { throw RuntimeError(value.stats.error) }
        }
    }
    func snapshot() -> CaptureStats {
        state.withLock { value in
            if let recording = value.recording {
                let stats = recording.statistics()
                value.stats.previewError = stats.previewError ?? ""
                value.stats.previewBytes = stats.previewBytes
                value.stats.droppedFrames = stats.previewDroppedVideoFrames
            }
            if let file = value.file, let attributes = try? FileManager.default.attributesOfItem(atPath: file.path),
               let size = attributes[.size] as? NSNumber { value.stats.archiveBytes = size.uint64Value }
            return value.stats
        }
    }
    func recordStatistics() {
        let stats = snapshot()
        let source = NodeClock.nowNanoseconds()
        state.withLock { value in
            let error = [stats.error, stats.previewError].filter { !$0.isEmpty }.joined(separator: "; ")
            if !error.isEmpty, error != value.lastLoggedError, let rec = value.recording {
                // A failed storage device may also reject the diagnostic itself.
                let node = String(prefix.dropLast("/world".count))
                try? rec.logText(entity:"\(node)/recording_statistics/errors",time:value.clock.map(source),source:source,text:error)
                value.lastLoggedError = error
            }
        }
        write(source) { rec, time, value in
            let elapsed = Double(source - value.lastStatisticsTime) / 1_000_000_000
            let mbps = value.lastStatisticsTime == 0 || elapsed <= 0 ? 0 :
                Double(stats.previewBytes - min(stats.previewBytes, value.lastPreviewBytes)) * 8 / elapsed / 1_000_000
            let metrics: [(String, Double)] = [
                ("preview_mbps", mbps), ("preview_bytes_sent", Double(stats.previewBytes)),
                ("preview_frames_dropped", Double(stats.droppedFrames)), ("archive_bytes", Double(stats.archiveBytes)),
                ("clock_uncertainty_ms", Double(value.clock.uncertainty_ns) / 1_000_000)
            ]
            let node = String(prefix.dropLast("/world".count))
            for (name, metric) in metrics {
                try rec.logScalar(entity:"\(node)/recording_statistics/\(name)",time:time,source:source,value:metric)
            }
            value.lastStatisticsTime = source; value.lastPreviewBytes = stats.previewBytes
        }
    }
    private func write(_ source: Int64, _ body: (RerunRecording, Int64, inout State) throws -> Void) {
        state.withLock { value in
            guard let recording = value.recording, value.stats.error.isEmpty else { return }
            do { try body(recording, value.clock.map(source), &value); value.stats.samples += 1 }
            catch { value.stats.error = String(describing:error) }
        }
    }
    private func pinhole(_ rec: RerunRecording, _ path: String, _ time: Int64, _ source: Int64, _ intrinsics: CameraIntrinsics) throws {
        try rec.logPinhole(entity:path, time:time, source:source, fx:Float(intrinsics.fx), fy:Float(intrinsics.fy), cx:Float(intrinsics.cx), cy:Float(intrinsics.cy), width:intrinsics.width, height:intrinsics.height)
    }
    func video(streamID: String, source: Int64, data: Data, keyframe: Bool) {
        write(source) { rec, time, _ in
            let camera = String(streamID.split(separator:"/").last!)
            try rec.logVideo(entity:"\(prefix)/rig/\(camera)/image", time:time, source:source, data:data, keyframe:keyframe)
        }
    }
    func arkit(source: Int64, data: Data, keyframe: Bool, world: WorldPose, depth: ArkitDepthFrame?) {
        write(source) { rec, time, value in
            let camera = "\(prefix)/camera"
            try rec.logTransform(entity:camera, time:time, source:source,
                translation:[Float(world.translationX),Float(world.translationY),Float(world.translationZ)],
                quaternion:[Float(world.quaternionX),Float(world.quaternionY),Float(world.quaternionZ),Float(world.quaternionW)])
            if value.calibrations[camera + "/pinhole"] != world.intrinsics {
                try pinhole(rec,camera + "/pinhole",time,source,world.intrinsics); value.calibrations[camera + "/pinhole"] = world.intrinsics
            }
            try rec.logVideo(entity:camera + "/pinhole/video", time:time, source:source, data:data, keyframe:keyframe)
            if let depth {
                guard let png = DepthPNG.encode(width:Int(depth.width),height:Int(depth.height),rowStrideBytes:Int(depth.width)*2,data:depth.depthMillimetersLE) else { throw RuntimeError("depth PNG encoding failed") }
                guard let intrinsics = world.intrinsics.scaled(width:depth.width,height:depth.height) else {
                    throw RuntimeError("invalid ARKit camera calibration")
                }
                if value.calibrations[camera + "/pinhole_lowres"] != intrinsics {
                    try pinhole(rec,camera + "/pinhole_lowres",time,source,intrinsics); value.calibrations[camera + "/pinhole_lowres"] = intrinsics
                }
                try rec.logDepth(entity:camera + "/pinhole_lowres/depth",time:time,source:source,data:png)
                if value.confidence, let confidence = depth.confidence {
                    try rec.logConfidence(entity:camera + "/pinhole_lowres/confidence",time:time,source:source,data:confidence,width:depth.width,height:depth.height)
                }
            }
        }
    }
    func depth(source: Int64, packed: PackedDepthBuffer) {
        write(source) { rec,time,value in
            let path = "\(prefix)/rig/depth"
            if let intrinsics = value.calibrations[path]?.scaled(width:UInt32(packed.width),height:UInt32(packed.height)),
               value.loggedDepthIntrinsics != intrinsics {
                try pinhole(rec,path,time,source,intrinsics)
                value.loggedDepthIntrinsics = intrinsics
            }
            guard let png = DepthPNG.encode(width:packed.width,height:packed.height,rowStrideBytes:packed.rowStrideBytes,data:packed.data) else { throw RuntimeError("depth PNG encoding failed") }
            try rec.logDepth(entity:"\(prefix)/rig/depth/image",time:time,source:source,data:png)
        }
    }
    func imu(source: Int64, accel: (Double,Double,Double), gyro: (Double,Double,Double)) {
        write(source) { rec,time,_ in
            for (name,value) in zip(["accel_x","accel_y","accel_z","gyro_x","gyro_y","gyro_z"], [accel.0,accel.1,accel.2,gyro.0,gyro.1,gyro.2]) {
                try rec.logScalar(entity:"\(prefix)/imu/\(name)",time:time,source:source,value:value)
            }
        }
    }
    func attitude(source: Int64, attitude: DeviceAttitude) {
        write(source) { rec,time,_ in
            let q = simd_quatf(ix:Float(attitude.quaternionX),iy:Float(attitude.quaternionY),iz:Float(attitude.quaternionZ),r:Float(attitude.quaternionW))
            let b = simd_quatf(angle:-.pi/2,axis:SIMD3<Float>(1,0,0))
            let c = simd_quatf(angle:-.pi/2,axis:SIMD3<Float>(0,0,1))
            let mapped = (b*q*c).vector
            try rec.logTransform(entity:"\(prefix)/rig",time:time,source:source,translation:[0,0,0],quaternion:[mapped.x,mapped.y,mapped.z,mapped.w])
        }
    }
    func calibrate(_ values: [CameraCalibration]) {
        let source = NodeClock.nowNanoseconds()
        write(source) { rec,time,state in
            for calibration in values {
                let name = calibration.streamID.hasPrefix("depth/") ? "depth" : String(calibration.streamID.split(separator:"/").last!)
                let path = "\(prefix)/rig/\(name)"
                if name == "depth" { state.loggedDepthIntrinsics = nil }
                else { try pinhole(rec,path,time,source,calibration.intrinsics) }
                state.calibrations[path] = calibration.intrinsics
                let m = calibration.parentFromCamera.values
                if m.count == 16 {
                    let matrix = simd_float4x4(columns:(SIMD4(m[0],m[1],m[2],m[3]),SIMD4(m[4],m[5],m[6],m[7]),SIMD4(m[8],m[9],m[10],m[11]),SIMD4(m[12],m[13],m[14],m[15])))
                    let q = simd_quatf(matrix).vector
                    try rec.logTransform(entity:path,time:time,source:source,translation:[m[12],m[13],m[14]],quaternion:[q.x,q.y,q.z,q.w])
                }
            }
        }
    }
}

extension NetworkNodeRuntime {
    public nonisolated func submitVideoSample(streamID: String, sourceTimestampNs: Int64, keyframe: Bool, codecConfigId: UInt32, payload: Data) {
        writer.video(streamID:streamID,source:sourceTimestampNs,data:payload,keyframe:keyframe)
    }
    public nonisolated func submitArkitFrame(sourceTimestampNs: Int64, keyframe: Bool, codecConfigId: UInt32, payload: Data, world: WorldPose, depth: ArkitDepthFrame?) {
        writer.arkit(source:sourceTimestampNs,data:payload,keyframe:keyframe,world:world,depth:depth)
    }
    public nonisolated func submitDepthSample(sourceTimestampNs: Int64, packed: PackedDepthBuffer) { writer.depth(source:sourceTimestampNs,packed:packed) }
    public nonisolated func submitImuSample(sourceTimestampNs: Int64, accel: (x:Double,y:Double,z:Double), gyro: (x:Double,y:Double,z:Double)) {
        writer.imu(source:sourceTimestampNs,accel:accel,gyro:gyro)
    }
    public nonisolated func submitMotionPose(sourceTimestampNs: Int64, attitude: DeviceAttitude) { writer.attitude(source:sourceTimestampNs,attitude:attitude) }
}
