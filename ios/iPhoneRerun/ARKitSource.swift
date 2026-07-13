import ARKit
import Foundation
import StreamCore
import simd

/// World-tracking ARKit session whose camera frames feed the shared H264
/// encoder, pairing every encoded access unit with that frame's camera pose
/// and intrinsics. start()/stop() are idempotent.
final class ARKitSource: NSObject, ARSessionDelegate, @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.emve.iphonererun.arkit")
    private var session: ARSession?
    private var encoder: H264Encoder?
    private var capturedCount = 0

    var onEncodedSample: (@Sendable (_ ptsNs: Int64, _ keyframe: Bool, _ data: Data, _ pose: ArkitPoseHeader) -> Void)?
    var onCounters: (@Sendable (_ captured: Int) -> Void)?
    var onError: (@Sendable (String) -> Void)?

    func start() {
        queue.async { self.startLocked() }
    }

    func stop() {
        queue.async { self.stopLocked() }
    }

    private func startLocked() {
        guard session == nil else { return }
        guard ARWorldTrackingConfiguration.isSupported else {
            onError?("ARKit world tracking unsupported on this device")
            return
        }
        let configuration = ARWorldTrackingConfiguration()
        configuration.worldAlignment = .gravity
        if let format = Self.preferredVideoFormat() {
            configuration.videoFormat = format
        }
        let session = ARSession()
        session.delegateQueue = queue
        session.delegate = self
        self.session = session
        capturedCount = 0
        session.run(configuration)
        let resolution = configuration.videoFormat.imageResolution
        appLog.info("arkit: session started \(Int(resolution.width))x\(Int(resolution.height))@\(configuration.videoFormat.framesPerSecond)")
    }

    private func stopLocked() {
        session?.pause()
        session?.delegate = nil
        session = nil
        encoder?.invalidate()
        encoder = nil
        appLog.info("arkit: session stopped (captured=\(capturedCount))")
    }

    /// Smallest 30 fps format keeps encode and network load close to the
    /// ultra-wide path; ARKit defaults to 60 fps at full sensor resolution.
    private static func preferredVideoFormat() -> ARConfiguration.VideoFormat? {
        ARWorldTrackingConfiguration.supportedVideoFormats
            .filter { $0.framesPerSecond == 30 }
            .min { $0.imageResolution.width < $1.imageResolution.width }
    }

    // MARK: - ARSessionDelegate (on `queue`)

    func session(_ session: ARSession, didUpdate frame: ARFrame) {
        let pixelBuffer = frame.capturedImage
        if encoder == nil {
            do {
                encoder = try H264Encoder(
                    width: Int32(CVPixelBufferGetWidth(pixelBuffer)),
                    height: Int32(CVPixelBufferGetHeight(pixelBuffer)),
                    callbackQueue: queue
                )
            } catch {
                appLog.error("arkit: encoder creation failed: \(error)")
                onError?(String(describing: error))
                stopLocked()
                return
            }
        }
        guard let encoder else { return }
        capturedCount += 1
        let pose = Self.poseHeader(from: frame.camera)
        encoder.encode(
            imageBuffer: pixelBuffer,
            presentationTimeStamp: CMTime(seconds: frame.timestamp, preferredTimescale: 1_000_000_000)
        ) { [weak self] ptsNs, keyframe, data in
            self?.onEncodedSample?(ptsNs, keyframe, data, pose)
        }
        if capturedCount % 150 == 0 {
            onCounters?(capturedCount)
        }
    }

    func session(_ session: ARSession, didFailWithError error: Error) {
        appLog.error("arkit: session failed: \(error)")
        onError?(String(describing: error))
        stopLocked()
    }

    func sessionWasInterrupted(_ session: ARSession) {
        // e.g. app backgrounded or camera claimed elsewhere; ARKit resumes
        // the session itself when the interruption ends.
        appLog.info("arkit: session interrupted")
    }

    func sessionInterruptionEnded(_ session: ARSession) {
        appLog.info("arkit: session interruption ended")
    }

    private static func poseHeader(from camera: ARCamera) -> ArkitPoseHeader {
        let transform = camera.transform
        let rotation = simd_quatf(transform)
        let intrinsics = camera.intrinsics
        return ArkitPoseHeader(
            translation: SIMD3(transform.columns.3.x, transform.columns.3.y, transform.columns.3.z),
            quaternionXYZW: rotation.vector,
            intrinsics: SIMD4(
                intrinsics.columns.0.x,
                intrinsics.columns.1.y,
                intrinsics.columns.2.x,
                intrinsics.columns.2.y
            ),
            resolutionWH: SIMD2(
                Int(camera.imageResolution.width),
                Int(camera.imageResolution.height)
            )
        )
    }
}
