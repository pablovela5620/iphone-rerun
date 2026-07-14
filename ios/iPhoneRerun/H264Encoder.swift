import CoreMedia
import Foundation
import StreamCore
import VideoToolbox

enum H264EncoderError: Error {
    case compressionSessionCreation(OSStatus)
}

/// Realtime VideoToolbox H264 encoder emitting Annex-B access units with
/// SPS/PPS inline on keyframes. Shared by the ultra-wide and ARKit sources.
/// Not thread-safe: callers own a serial queue.
final class H264Encoder {
    private let compressionSession: VTCompressionSession
    private let callbackQueue: DispatchQueue

    /// - Parameter callbackQueue: serial queue on which `onSample` closures run.
    init(width: Int32, height: Int32, callbackQueue: DispatchQueue) throws {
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
        VTSessionSetProperty(session, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
        VTSessionSetProperty(session, key: kVTCompressionPropertyKey_ProfileLevel, value: kVTProfileLevel_H264_Main_AutoLevel)
        // ~0.15 bits/pixel/frame at 30 fps: ≈4 Mbps at 720p, ≈12 Mbps for the
        // larger ARKit formats — a fixed bitrate starved the bigger frames.
        let averageBitRate = Int(Double(width) * Double(height) * 30.0 * 0.15)
        VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate, value: averageBitRate as CFNumber)
        VTSessionSetProperty(session, key: kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, value: 1.0 as CFNumber)
        VTSessionSetProperty(session, key: kVTCompressionPropertyKey_MaxKeyFrameInterval, value: 30 as CFNumber)
        VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
        VTCompressionSessionPrepareToEncodeFrames(session)
        self.compressionSession = session
        self.callbackQueue = callbackQueue
    }

    /// Encode one frame; `onSample` runs on `callbackQueue` with the frame's
    /// Annex-B access unit. The closure captures per-frame context (e.g. an
    /// ARKit pose) naturally.
    func encode(
        imageBuffer: CVImageBuffer,
        presentationTimeStamp: CMTime,
        onSample: @escaping (_ ptsNs: Int64, _ keyframe: Bool, _ data: Data) -> Void
    ) {
        VTCompressionSessionEncodeFrame(
            compressionSession,
            imageBuffer: imageBuffer,
            presentationTimeStamp: presentationTimeStamp,
            duration: .invalid,
            frameProperties: nil,
            infoFlagsOut: nil
        ) { [callbackQueue] status, _, encodedBuffer in
            // VideoToolbox invokes this on its own thread; hop to the caller's queue.
            guard status == noErr, let encodedBuffer else {
                if status != noErr {
                    appLog.error("encoder: VTCompressionSession frame failed, status=\(status)")
                }
                return
            }
            callbackQueue.async {
                guard let sample = Self.annexBSample(from: encodedBuffer) else { return }
                onSample(sample.ptsNs, sample.keyframe, sample.data)
            }
        }
    }

    func invalidate() {
        VTCompressionSessionCompleteFrames(compressionSession, untilPresentationTimeStamp: .invalid)
        VTCompressionSessionInvalidate(compressionSession)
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
        CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
            formatDescription, parameterSetIndex: 0, parameterSetPointerOut: nil,
            parameterSetSizeOut: nil, parameterSetCountOut: &parameterSetCount,
            nalUnitHeaderLengthOut: &nalLengthSize
        )
        if keyframe {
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
        }

        var totalLength = 0
        var dataPointer: UnsafeMutablePointer<CChar>?
        let status = CMBlockBufferGetDataPointer(
            dataBuffer, atOffset: 0, lengthAtOffsetOut: nil,
            totalLengthOut: &totalLength, dataPointerOut: &dataPointer
        )
        guard status == kCMBlockBufferNoErr, let dataPointer else { return nil }
        let avccData = Data(bytes: dataPointer, count: totalLength)

        guard let accessUnit = try? AnnexB.accessUnit(
            fromAVCC: avccData,
            nalLengthSize: Int(nalLengthSize),
            parameterSets: parameterSets,
            isKeyframe: keyframe
        ) else {
            appLog.error("encoder: Annex-B conversion failed")
            return nil
        }
        let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        return (Int64(pts.seconds * 1_000_000_000), keyframe, accessUnit)
    }
}
