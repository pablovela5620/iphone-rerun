import AVFoundation
import Foundation
import StreamCore
import Synchronization
import VideoToolbox

enum CaptureEncoderError: Error {
    case noUltraWideCamera
    case cannotAddInput
    case cannotAddOutput
    case compressionSessionCreation(OSStatus)
}

/// Rear ultra-wide 720p30 capture feeding a realtime VideoToolbox H264
/// encoder that emits Annex-B access units (SPS/PPS inline on keyframes).
/// start()/stop() are idempotent; stop tears down deterministically so
/// reconnects never stack sessions or encoders.
final class CaptureEncoder: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, @unchecked Sendable {
    typealias EncodedSampleCallback = @Sendable (
        _ ptsNs: Int64, _ keyframe: Bool, _ codecConfigID: UInt32, _ data: Data
    ) -> Void
    private struct Callbacks: ~Copyable {
        var encodedSample: EncodedSampleCallback?
        var counters: (@Sendable (_ captured: Int) -> Void)?
        var error: (@Sendable (String) -> Void)?
    }

    private let queue = DispatchQueue(label: "com.emve.iphonererun.capture")
    private let callbacks = Mutex(Callbacks())
    private var session: AVCaptureSession?
    private var compressionSession: VTCompressionSession?
    private var capturedCount = 0
    private var encodedCount = 0
    private var codecConfigID: UInt32 = 0
    private var generation: UInt64 = 0

    var onEncodedSample: EncodedSampleCallback? {
        get { callbacks.withLock { $0.encodedSample } }
        set { callbacks.withLock { $0.encodedSample = newValue } }
    }
    var onCounters: (@Sendable (_ captured: Int) -> Void)? {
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

    private func startLocked() throws {
        guard session == nil else { return }
        generation &+= 1
        do {
            try setUpLocked()
            appLog.info("encoder: capture session started")
        } catch {
            appLog.error("encoder: start failed: \(error)")
            callbacks.withLock { $0.error }?(String(describing: error))
            stopLocked()
            throw error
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

        var compression: VTCompressionSession?
        let status = VTCompressionSessionCreate(
            allocator: nil,
            width: 1280,
            height: 720,
            codecType: kCMVideoCodecType_H264,
            encoderSpecification: nil,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: nil,
            refcon: nil,
            compressionSessionOut: &compression
        )
        guard status == noErr, let compression else {
            throw CaptureEncoderError.compressionSessionCreation(status)
        }
        codecConfigID &+= 1
        if codecConfigID == 0 { codecConfigID = 1 }
        VTSessionSetProperty(compression, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
        VTSessionSetProperty(compression, key: kVTCompressionPropertyKey_ProfileLevel, value: kVTProfileLevel_H264_Main_AutoLevel)
        VTSessionSetProperty(compression, key: kVTCompressionPropertyKey_AverageBitRate, value: 4_000_000 as CFNumber)
        VTSessionSetProperty(compression, key: kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, value: 1.0 as CFNumber)
        VTSessionSetProperty(compression, key: kVTCompressionPropertyKey_MaxKeyFrameInterval, value: 30 as CFNumber)
        VTSessionSetProperty(compression, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
        VTCompressionSessionPrepareToEncodeFrames(compression)

        self.session = session
        self.compressionSession = compression
        capturedCount = 0
        encodedCount = 0
        session.startRunning()
    }

    private func stopLocked() {
        generation &+= 1
        if let compressionSession {
            VTCompressionSessionCompleteFrames(compressionSession, untilPresentationTimeStamp: .invalid)
            VTCompressionSessionInvalidate(compressionSession)
        }
        compressionSession = nil
        session?.stopRunning()
        session = nil
        appLog.info("encoder: capture session stopped (captured=\(capturedCount) encoded=\(encodedCount))")
    }

    // MARK: - Capture delegate (on `queue`)

    func captureOutput(
        _ output: AVCaptureOutput,
        didOutput sampleBuffer: CMSampleBuffer,
        from connection: AVCaptureConnection
    ) {
        guard let compressionSession,
              let imageBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        capturedCount += 1
        let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        let generation = generation
        let codecConfigID = codecConfigID
        VTCompressionSessionEncodeFrame(
            compressionSession,
            imageBuffer: imageBuffer,
            presentationTimeStamp: pts,
            duration: .invalid,
            frameProperties: nil,
            infoFlagsOut: nil
        ) { [weak self] status, _, encodedBuffer in
            // VideoToolbox invokes this on its own thread; hop back to `queue`.
            guard let self, status == noErr, let encodedBuffer else { return }
            self.queue.async {
                self.handleEncoded(
                    encodedBuffer,
                    generation: generation,
                    codecConfigID: codecConfigID
                )
            }
        }
        if capturedCount % 150 == 0 {
            callbacks.withLock { $0.counters }?(capturedCount)
        }
    }

    private func handleEncoded(
        _ sampleBuffer: CMSampleBuffer,
        generation: UInt64,
        codecConfigID: UInt32
    ) {
        guard generation == self.generation else { return }
        guard let dataBuffer = CMSampleBufferGetDataBuffer(sampleBuffer),
              let formatDescription = CMSampleBufferGetFormatDescription(sampleBuffer) else { return }

        let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false)
        var keyframe = true
        if let attachments = attachments as? [[CFString: Any]], let first = attachments.first {
            keyframe = !(first[kCMSampleAttachmentKey_NotSync] as? Bool ?? false)
        }

        var parameterSets: [Data] = []
        var nalLengthSize: Int32 = 4
        if keyframe {
            var parameterSetCount = 0
            CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                formatDescription, parameterSetIndex: 0, parameterSetPointerOut: nil,
                parameterSetSizeOut: nil, parameterSetCountOut: &parameterSetCount,
                nalUnitHeaderLengthOut: &nalLengthSize
            )
            for index in 0..<parameterSetCount {
                var pointer: UnsafePointer<UInt8>?
                var size = 0
                let status = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                    formatDescription, parameterSetIndex: index, parameterSetPointerOut: &pointer,
                    parameterSetSizeOut: &size, parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil
                )
                if status == noErr, let pointer {
                    parameterSets.append(Data(bytes: pointer, count: size))
                }
            }
        } else {
            CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                formatDescription, parameterSetIndex: 0, parameterSetPointerOut: nil,
                parameterSetSizeOut: nil, parameterSetCountOut: nil,
                nalUnitHeaderLengthOut: &nalLengthSize
            )
        }

        var totalLength = 0
        var dataPointer: UnsafeMutablePointer<CChar>?
        let status = CMBlockBufferGetDataPointer(
            dataBuffer, atOffset: 0, lengthAtOffsetOut: nil,
            totalLengthOut: &totalLength, dataPointerOut: &dataPointer
        )
        guard status == kCMBlockBufferNoErr, let dataPointer else { return }
        let avccData = Data(bytes: dataPointer, count: totalLength)

        do {
            let accessUnit = try AnnexB.accessUnit(
                fromAVCC: avccData,
                nalLengthSize: Int(nalLengthSize),
                parameterSets: parameterSets,
                isKeyframe: keyframe
            )
            // AVFoundation PTS uses the mach absolute/uptime timebase, the
            // same domain as NodeClock.nowNanoseconds().
            let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
            let ptsNs = Int64(pts.seconds * 1_000_000_000)
            encodedCount += 1
            callbacks.withLock { $0.encodedSample }?(ptsNs, keyframe, codecConfigID, accessUnit)
        } catch {
            appLog.error("encoder: Annex-B conversion failed: \(error)")
        }
    }
}
