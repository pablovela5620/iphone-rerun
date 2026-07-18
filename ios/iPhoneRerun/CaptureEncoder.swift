import AVFoundation
import Foundation
import StreamCore
import Synchronization

enum CaptureEncoderError: Error {
    case noUltraWideCamera
    case cannotAddInput
    case cannotAddOutput
}

/// Rear ultra-wide capture. Its resolution, cadence, and bitrate remain the
/// V1 values: 1280x720, 30 fps, and 4 Mbps.
final class CaptureEncoder: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, @unchecked Sendable {
    typealias EncodedSampleCallback = @Sendable (
        _ ptsNs: Int64, _ keyframe: Bool, _ codecConfigID: UInt32, _ data: Data
    ) -> Void
    private struct Callbacks: ~Copyable {
        var encodedSample: EncodedSampleCallback?
        var counters: (@Sendable (Int) -> Void)?
        var error: (@Sendable (String) -> Void)?
    }

    private let queue = DispatchQueue(label: "com.emve.iphonererun.capture")
    private let callbacks = Mutex(Callbacks())
    private let codecConfigIDs: CodecConfigIDAllocator
    private var session: AVCaptureSession?
    private var encoder: H264Encoder?
    private var capturedCount = 0
    private var encodedCount = 0
    private var generation: UInt64 = 0

    init(codecConfigIDs: CodecConfigIDAllocator) {
        self.codecConfigIDs = codecConfigIDs
    }

    var onEncodedSample: EncodedSampleCallback? {
        get { callbacks.withLock { $0.encodedSample } }
        set { callbacks.withLock { $0.encodedSample = newValue } }
    }
    var onCounters: (@Sendable (Int) -> Void)? {
        get { callbacks.withLock { $0.counters } }
        set { callbacks.withLock { $0.counters = newValue } }
    }
    var onError: (@Sendable (String) -> Void)? {
        get { callbacks.withLock { $0.error } }
        set { callbacks.withLock { $0.error = newValue } }
    }

    func start() async throws {
        try await withCheckedThrowingContinuation { continuation in
            queue.async {
                do {
                    try self.startLocked()
                    continuation.resume()
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    func stop() async {
        await withCheckedContinuation { continuation in
            queue.async {
                self.stopLocked()
                continuation.resume()
            }
        }
    }

    func requestKeyframe() { queue.async { self.encoder?.requestKeyframe() } }

    private func startLocked() throws {
        guard session == nil else { return }
        generation &+= 1
        do {
            try setUpLocked()
            appLog.info("ultrawide: capture session started")
        } catch {
            appLog.error("ultrawide: start failed: \(error)")
            callbacks.withLock { $0.error }?(String(describing: error))
            stopLocked()
            throw error
        }
    }

    private func setUpLocked() throws {
        guard let device = AVCaptureDevice.default(
            .builtInUltraWideCamera,
            for: .video,
            position: .back
        ) else { throw CaptureEncoderError.noUltraWideCamera }

        let session = AVCaptureSession()
        session.sessionPreset = .hd1280x720
        let input = try AVCaptureDeviceInput(device: device)
        guard session.canAddInput(input) else { throw CaptureEncoderError.cannotAddInput }
        session.addInput(input)

        let output = AVCaptureVideoDataOutput()
        output.videoSettings = [
            kCVPixelBufferPixelFormatTypeKey as String:
                kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ]
        output.alwaysDiscardsLateVideoFrames = true
        output.setSampleBufferDelegate(self, queue: queue)
        guard session.canAddOutput(output) else { throw CaptureEncoderError.cannotAddOutput }
        session.addOutput(output)

        try device.lockForConfiguration()
        device.activeVideoMinFrameDuration = CMTime(value: 1, timescale: 30)
        device.activeVideoMaxFrameDuration = CMTime(value: 1, timescale: 30)
        device.unlockForConfiguration()

        let codecConfigID = codecConfigIDs.allocate()
        let encoder = try H264Encoder(
            width: 1_280,
            height: 720,
            averageBitRate: 4_000_000,
            generation: generation,
            codecConfigID: codecConfigID,
            callbackQueue: queue
        )
        self.session = session
        self.encoder = encoder
        capturedCount = 0
        encodedCount = 0
        session.startRunning()
    }

    private func stopLocked() {
        generation &+= 1
        encoder?.invalidate()
        encoder = nil
        session?.stopRunning()
        session = nil
        appLog.info(
            "ultrawide: stopped (captured=\(capturedCount) encoded=\(encodedCount))"
        )
    }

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
        ) { [weak self] generation, ptsNs, keyframe, codecConfigID, data in
            guard let self, generation == self.generation else { return }
            self.encodedCount += 1
            self.callbacks.withLock { $0.encodedSample }?(
                ptsNs,
                keyframe,
                codecConfigID,
                data
            )
        }
        if capturedCount % 150 == 0 {
            callbacks.withLock { $0.counters }?(capturedCount)
        }
    }
}
