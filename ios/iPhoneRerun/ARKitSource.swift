import ARKit
import Foundation
import StreamCore
import Synchronization

/// Gravity-aligned ARKit world tracking pairing each H.264 access unit with its exact ARFrame pose/depth.
final class ARKitSource: NSObject, ARSessionDelegate, @unchecked Sendable {
    private struct Callbacks: ~Copyable {
        var onFrame: (@Sendable (Int64, Bool, Data, WorldPose, ArkitDepthFrame?) -> Void)?
        var onCounters: (@Sendable (Int) -> Void)?
        var onError: (@Sendable (String) -> Void)?
    }
    private let queue = DispatchQueue(label: "com.emve.iphonererun.arkit"), callbacks = Mutex(Callbacks())
    private var session: ARSession?, encoder: H264Encoder?, captured = 0, encoded = 0, generation: UInt64 = 0

    static var supportsDepth: Bool { ARWorldTrackingConfiguration.supportsFrameSemantics(.sceneDepth) }

    func setCallbacks(
        frame: (@Sendable (Int64, Bool, Data, WorldPose, ArkitDepthFrame?) -> Void)?,
        counters: (@Sendable (Int) -> Void)?,
        error: (@Sendable (String) -> Void)?
    ) {
        callbacks.withLock { $0.onFrame = frame; $0.onCounters = counters; $0.onError = error }
    }

    func start() async throws {
        try await withCheckedThrowingContinuation { cont in
            queue.async {
                do { try self.startLocked(); cont.resume() } catch { cont.resume(throwing: error) }
            }
        }
    }

    func stop() async { await withCheckedContinuation { cont in queue.async { self.stopLocked(); cont.resume() } } }
    func requestKeyframe() { queue.async { self.encoder?.requestKeyframe() } }

    func resumeCamera() {
        queue.async {
            guard let session = self.session else { return }
            // A background interruption can leave VideoToolbox accepting no more frames.
            self.generation &+= 1; self.encoder?.invalidate(); self.encoder = nil
            session.pause(); session.run(self.makeConfiguration())
        }
    }

    private func startLocked() throws {
        guard session == nil else { return }
        encoder?.invalidate(); encoder = nil
        guard ARWorldTrackingConfiguration.isSupported else {
            let msg = "ARKit world tracking unsupported on this device"
            callbacks.withLock { $0.onError }?(msg)
            throw NSError(domain: "ARKitSource", code: 1, userInfo: [NSLocalizedDescriptionKey: msg])
        }
        generation &+= 1; captured = 0; encoded = 0
        let cfg = makeConfiguration(), s = ARSession()
        s.delegateQueue = queue; s.delegate = self; session = s
        s.run(cfg)
        let r = cfg.videoFormat.imageResolution
        appLog.info("arkit: started \(Int(r.width))x\(Int(r.height))@\(cfg.videoFormat.framesPerSecond)")
    }

    private func makeConfiguration() -> ARWorldTrackingConfiguration {
        let cfg = ARWorldTrackingConfiguration()
        cfg.worldAlignment = .gravity
        let thirty = ARWorldTrackingConfiguration.supportedVideoFormats.filter { $0.framesPerSecond == 30 }
        let uw = thirty.filter { $0.captureDeviceType == .builtInUltraWideCamera }
        if let fmt = (uw.isEmpty ? thirty : uw).min(by: { $0.imageResolution.width * $0.imageResolution.height < $1.imageResolution.width * $1.imageResolution.height }) {
            cfg.videoFormat = fmt
        }
        if Self.supportsDepth { cfg.frameSemantics.insert(.sceneDepth) }
        return cfg
    }

    private func stopLocked() {
        generation &+= 1; session?.pause(); session?.delegate = nil; session = nil
        encoder?.invalidate(); encoder = nil
        appLog.info("arkit: stopped (captured=\(captured) encoded=\(encoded))")
    }

    func session(_ session: ARSession, didUpdate frame: ARFrame) {
        guard session === self.session else { return }
        let pb = frame.capturedImage, pts = CMTime(seconds: frame.timestamp, preferredTimescale: 1_000_000_000)
        if encoder == nil {
            do { encoder = try H264Encoder(for: pb, generation: generation, callbackQueue: queue) }
            catch { failLocked("encoder creation failed: \(error)"); return }
        }
        guard let encoder else { return }
        captured += 1
        let cam = frame.camera
        let pose = WorldPose(transform: cam.transform, intrinsics: cam.intrinsics,
                             width: UInt32(cam.imageResolution.width), height: UInt32(cam.imageResolution.height))
        let depth = Self.extractDepth(from: frame.sceneDepth)
        encoder.encode(imageBuffer: pb, pts: pts) { [weak self] gen, ptsNs, kf, data in
            guard let self, gen == self.generation else { return }
            self.encoded += 1
            self.callbacks.withLock { $0.onFrame }?(ptsNs, kf, data, pose, depth)
        }
        if captured % 150 == 0 { callbacks.withLock { $0.onCounters }?(captured) }
    }

    func session(_ session: ARSession, didFailWithError error: Error) {
        guard session === self.session else { return }
        failLocked("session failed: \(error)")
    }

    private func failLocked(_ msg: String) {
        appLog.error("arkit: \(msg)"); stopLocked(); callbacks.withLock { $0.onError }?(msg)
    }

    private static func extractDepth(from sceneDepth: ARDepthData?) -> ArkitDepthFrame? {
        guard let sceneDepth else { return nil }
        let map = sceneDepth.depthMap
        CVPixelBufferLockBaseAddress(map, .readOnly); defer { CVPixelBufferUnlockBaseAddress(map, .readOnly) }
        guard CVPixelBufferGetPixelFormatType(map) == kCVPixelFormatType_DepthFloat32,
              let base = CVPixelBufferGetBaseAddress(map) else { return nil }
        let w = CVPixelBufferGetWidth(map), h = CVPixelBufferGetHeight(map)
        let stride = CVPixelBufferGetBytesPerRow(map) / MemoryLayout<Float>.size
        let packed = DepthConversion.uint16MillimetersLE(
            values: UnsafeBufferPointer(start: base.assumingMemoryBound(to: Float.self), count: stride * h),
            width: w, height: h, sourceRowStride: stride
        )
        let conf: Data? = sceneDepth.confidenceMap.flatMap { cmap in
            CVPixelBufferLockBaseAddress(cmap, .readOnly); defer { CVPixelBufferUnlockBaseAddress(cmap, .readOnly) }
            guard CVPixelBufferGetWidth(cmap) == w, CVPixelBufferGetHeight(cmap) == h,
                  let cbase = CVPixelBufferGetBaseAddress(cmap) else { return nil }
            let rowStride = CVPixelBufferGetBytesPerRow(cmap), ptr = cbase.assumingMemoryBound(to: UInt8.self)
            var out = Data(capacity: w * h)
            for row in 0..<h { out.append(ptr.advanced(by: row * rowStride), count: w) }
            return out
        }
        return ArkitDepthFrame(width: UInt32(w), height: UInt32(h), depthMillimetersLE: packed.data, confidence: conf)
    }
}
