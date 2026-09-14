import CoreMedia
import Foundation
import StreamCore
import VideoToolbox

enum H264EncoderError: Error {
    case compressionSessionCreation(OSStatus)
}

/// Queue-confined realtime H.264 encoder shared by both capture sources.
/// A generation and codec config id are immutable for the encoder lifetime.
final class H264Encoder: @unchecked Sendable {
    typealias SampleCallback = @Sendable (
        _ generation: UInt64, _ ptsNs: Int64, _ keyframe: Bool,
        _ codecConfigID: UInt32, _ data: Data
    ) -> Void

    let generation: UInt64
    let codecConfigID: UInt32
    private let compressionSession: VTCompressionSession
    private let callbackQueue: DispatchQueue
    private var acceptingCallbacks = true
    private var forceNextKeyframe = false

    init(
        width: Int32,
        height: Int32,
        framesPerSecond: Int32 = 30,
        averageBitRate: Int,
        generation: UInt64,
        codecConfigID: UInt32,
        callbackQueue: DispatchQueue
    ) throws {
        var session: VTCompressionSession?
        let status = VTCompressionSessionCreate(
            allocator: nil,
            width: width,
            height: height,
            codecType: kCMVideoCodecType_H264,
            encoderSpecification: nil,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: nil,
            refcon: nil,
            compressionSessionOut: &session
        )
        guard status == noErr, let session else {
            throw H264EncoderError.compressionSessionCreation(status)
        }
        self.generation = generation
        self.codecConfigID = codecConfigID
        self.compressionSession = session
        self.callbackQueue = callbackQueue

        set(kVTCompressionPropertyKey_RealTime, kCFBooleanTrue)
        set(kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_Main_AutoLevel)
        set(kVTCompressionPropertyKey_AverageBitRate, averageBitRate as CFNumber)
        set(kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, 1.0 as CFNumber)
        set(kVTCompressionPropertyKey_MaxKeyFrameInterval, framesPerSecond as CFNumber)
        set(kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse)
        let prepareStatus = VTCompressionSessionPrepareToEncodeFrames(session)
        if prepareStatus != noErr {
            appLog.error("encoder: prepare failed, status=\(prepareStatus)")
        }
    }

    static func forImageBuffer(
        _ buffer: CVImageBuffer,
        generation: UInt64,
        codecConfigID: UInt32,
        callbackQueue: DispatchQueue
    ) throws -> H264Encoder {
        let width = CVPixelBufferGetWidth(buffer)
        let height = CVPixelBufferGetHeight(buffer)
        return try H264Encoder(
            width: Int32(width),
            height: Int32(height),
            averageBitRate: Int(Double(width * height) * 30 * 0.15),
            generation: generation,
            codecConfigID: codecConfigID,
            callbackQueue: callbackQueue
        )
    }

    func encode(
        imageBuffer: CVImageBuffer,
        presentationTimeStamp: CMTime,
        onSample: @escaping SampleCallback
    ) {
        let frameProperties: CFDictionary? = forceNextKeyframe
            ? [kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary
            : nil
        forceNextKeyframe = false
        let status = VTCompressionSessionEncodeFrame(
            compressionSession,
            imageBuffer: imageBuffer,
            presentationTimeStamp: presentationTimeStamp,
            duration: .invalid,
            frameProperties: frameProperties,
            infoFlagsOut: nil
        ) { [weak self] status, _, encodedBuffer in
            guard let self else { return }
            guard status == noErr, let encodedBuffer else {
                appLog.error("encoder: frame failed, status=\(status)")
                return
            }
            self.callbackQueue.async { [weak self] in
                guard let self, self.acceptingCallbacks,
                      let sample = Self.annexBSample(from: encodedBuffer) else { return }
                onSample(
                    self.generation,
                    sample.ptsNs,
                    sample.keyframe,
                    self.codecConfigID,
                    sample.data
                )
            }
        }
        if status != noErr {
            appLog.error("encoder: enqueue failed, status=\(status)")
        }
    }

    /// Queue-confined request for a fresh video keyframe. The next submitted
    /// frame is forced to be an IDR by VideoToolbox.
    func requestKeyframe() {
        callbackQueue.async { [weak self] in self?.forceNextKeyframe = true }
    }

    /// Completion barrier. Called on the owning serial queue before a new
    /// generation can be created.
    func invalidate() {
        let completionStatus = VTCompressionSessionCompleteFrames(
            compressionSession,
            untilPresentationTimeStamp: .invalid
        )
        if completionStatus != noErr {
            appLog.error("encoder: completion failed, status=\(completionStatus)")
        }
        acceptingCallbacks = false
        VTCompressionSessionInvalidate(compressionSession)
    }

    private func set(_ key: CFString, _ value: CFTypeRef) {
        let status = VTSessionSetProperty(compressionSession, key: key, value: value)
        if status != noErr {
            appLog.error("encoder: property \(key) failed, status=\(status)")
        }
    }

    private static func annexBSample(
        from sampleBuffer: CMSampleBuffer
    ) -> (ptsNs: Int64, keyframe: Bool, data: Data)? {
        guard let dataBuffer = CMSampleBufferGetDataBuffer(sampleBuffer),
              let formatDescription = CMSampleBufferGetFormatDescription(sampleBuffer) else { return nil }

        let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false)
        var keyframe = true
        if let attachments = attachments as? [[CFString: Any]], let first = attachments.first {
            keyframe = !(first[kCMSampleAttachmentKey_NotSync] as? Bool ?? false)
        }

        var parameterSets: [Data] = []
        var nalLengthSize: Int32 = 4
        var parameterSetCount = 0
        let formatStatus = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
            formatDescription,
            parameterSetIndex: 0,
            parameterSetPointerOut: nil,
            parameterSetSizeOut: nil,
            parameterSetCountOut: &parameterSetCount,
            nalUnitHeaderLengthOut: &nalLengthSize
        )
        guard formatStatus == noErr else {
            appLog.error("encoder: H264 format description failed, status=\(formatStatus)")
            return nil
        }
        if keyframe {
            for index in 0..<parameterSetCount {
                var pointer: UnsafePointer<UInt8>?
                var size = 0
                let status = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                    formatDescription,
                    parameterSetIndex: index,
                    parameterSetPointerOut: &pointer,
                    parameterSetSizeOut: &size,
                    parameterSetCountOut: nil,
                    nalUnitHeaderLengthOut: nil
                )
                if status == noErr, let pointer {
                    parameterSets.append(Data(bytes: pointer, count: size))
                } else {
                    appLog.error("encoder: parameter set \(index) failed, status=\(status)")
                }
            }
        }

        var totalLength = 0
        var dataPointer: UnsafeMutablePointer<CChar>?
        let blockStatus = CMBlockBufferGetDataPointer(
            dataBuffer,
            atOffset: 0,
            lengthAtOffsetOut: nil,
            totalLengthOut: &totalLength,
            dataPointerOut: &dataPointer
        )
        guard blockStatus == kCMBlockBufferNoErr, let dataPointer else {
            appLog.error("encoder: block buffer failed, status=\(blockStatus)")
            return nil
        }

        do {
            let accessUnit = try AnnexB.accessUnit(
                fromAVCC: Data(bytes: dataPointer, count: totalLength),
                nalLengthSize: Int(nalLengthSize),
                parameterSets: parameterSets,
                isKeyframe: keyframe
            )
            let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
            return (Int64(pts.seconds * 1_000_000_000), keyframe, accessUnit)
        } catch {
            appLog.error("encoder: Annex-B conversion failed: \(error)")
            return nil
        }
    }
}
