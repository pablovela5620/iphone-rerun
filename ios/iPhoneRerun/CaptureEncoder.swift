import AVFoundation
import Foundation

enum CaptureEncoderError: Error {
    case noUltraWideCamera
    case cannotAddInput
    case cannotAddOutput
}

/// Rear ultra-wide 720p30 capture feeding the shared H264 encoder.
/// start()/stop() are idempotent; stop tears down deterministically so
/// reconnects never stack sessions or encoders.
final class CaptureEncoder: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.emve.iphonererun.capture")
    private var session: AVCaptureSession?
    private var encoder: H264Encoder?
    private var capturedCount = 0

    var onEncodedSample: (@Sendable (_ ptsNs: Int64, _ keyframe: Bool, _ data: Data) -> Void)?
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
        do {
            try setUpLocked()
            appLog.info("ultrawide: capture session started")
        } catch {
            appLog.error("ultrawide: start failed: \(error)")
            onError?(String(describing: error))
            stopLocked()
        }
    }

    private func setUpLocked() throws {
        guard let device = AVCaptureDevice.default(
            .builtInUltraWideCamera, for: .video, position: .back
        ) else {
            throw CaptureEncoderError.noUltraWideCamera
        }

        let session = AVCaptureSession()
        session.sessionPreset = .hd1280x720
        let input = try AVCaptureDeviceInput(device: device)
        guard session.canAddInput(input) else { throw CaptureEncoderError.cannotAddInput }
        session.addInput(input)

        let output = AVCaptureVideoDataOutput()
        output.videoSettings = [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ]
        output.alwaysDiscardsLateVideoFrames = true
        output.setSampleBufferDelegate(self, queue: queue)
        guard session.canAddOutput(output) else { throw CaptureEncoderError.cannotAddOutput }
        session.addOutput(output)

        try device.lockForConfiguration()
        device.activeVideoMinFrameDuration = CMTime(value: 1, timescale: 30)
        device.activeVideoMaxFrameDuration = CMTime(value: 1, timescale: 30)
        device.unlockForConfiguration()

        self.encoder = try H264Encoder(width: 1280, height: 720, callbackQueue: queue)
        self.session = session
        capturedCount = 0
        session.startRunning()
    }

    private func stopLocked() {
        encoder?.invalidate()
        encoder = nil
        session?.stopRunning()
        session = nil
        appLog.info("ultrawide: capture session stopped (captured=\(capturedCount))")
    }

    // MARK: - Capture delegate (on `queue`)

    func captureOutput(
        _ output: AVCaptureOutput,
        didOutput sampleBuffer: CMSampleBuffer,
        from connection: AVCaptureConnection
    ) {
        guard let encoder,
              let imageBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        capturedCount += 1
        encoder.encode(
            imageBuffer: imageBuffer,
            presentationTimeStamp: CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        ) { [weak self] ptsNs, keyframe, data in
            self?.onEncodedSample?(ptsNs, keyframe, data)
        }
        if capturedCount % 150 == 0 {
            onCounters?(capturedCount)
        }
    }
}
