import CoreMedia
import Foundation
import StreamCore
import VideoToolbox

final class H264Encoder: @unchecked Sendable {
    typealias SampleCallback = @Sendable (UInt64, Int64, Bool, Data) -> Void
    private let generation: UInt64, session: VTCompressionSession, callbackQueue: DispatchQueue
    private var active = true, forceKeyframe = false

    init(for buffer: CVImageBuffer, generation: UInt64, callbackQueue: DispatchQueue) throws {
        let w = Int32(CVPixelBufferGetWidth(buffer)), h = Int32(CVPixelBufferGetHeight(buffer))
        var s: VTCompressionSession?
        let status = VTCompressionSessionCreate(allocator: nil, width: w, height: h, codecType: kCMVideoCodecType_H264,
                                                encoderSpecification: nil, imageBufferAttributes: nil, compressedDataAllocator: nil,
                                                outputCallback: nil, refcon: nil, compressionSessionOut: &s)
        guard status == noErr, let s else { throw NSError(domain: NSOSStatusErrorDomain, code: Int(status)) }
        self.generation = generation; self.session = s; self.callbackQueue = callbackQueue
        for (k, v) in [
            (kVTCompressionPropertyKey_RealTime, kCFBooleanTrue as CFTypeRef),
            (kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_Main_AutoLevel),
            (kVTCompressionPropertyKey_AverageBitRate, Int(Double(w * h) * 30 * 0.15) as CFNumber),
            (kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, 1.0 as CFNumber),
            (kVTCompressionPropertyKey_MaxKeyFrameInterval, 30 as CFNumber),
            (kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse),
        ] {
            let r = VTSessionSetProperty(s, key: k, value: v)
            if r != noErr { appLog.error("encoder: property \(k) failed, status=\(r)") }
        }
        let prep = VTCompressionSessionPrepareToEncodeFrames(s)
        if prep != noErr { appLog.error("encoder: prepare failed, status=\(prep)") }
    }

    func encode(imageBuffer: CVImageBuffer, pts: CMTime, onSample: @escaping SampleCallback) {
        let props: CFDictionary? = forceKeyframe ? [kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary : nil
        forceKeyframe = false
        let status = VTCompressionSessionEncodeFrame(session, imageBuffer: imageBuffer, presentationTimeStamp: pts,
                                                     duration: .invalid, frameProperties: props, infoFlagsOut: nil) { [weak self] status, _, sb in
            guard let self, status == noErr, let sb else {
                if status != noErr { appLog.error("encoder: frame failed, status=\(status)") }
                return
            }
            self.callbackQueue.async { [weak self] in
                guard let self, self.active, let sample = Self.annexBSample(from: sb) else { return }
                onSample(self.generation, sample.ptsNs, sample.keyframe, sample.data)
            }
        }
        if status != noErr { appLog.error("encoder: enqueue failed, status=\(status)") }
    }

    func requestKeyframe() { callbackQueue.async { [weak self] in self?.forceKeyframe = true } }

    func invalidate() {
        VTCompressionSessionCompleteFrames(session, untilPresentationTimeStamp: .invalid)
        active = false
        VTCompressionSessionInvalidate(session)
    }

    private static func annexBSample(from sb: CMSampleBuffer) -> (ptsNs: Int64, keyframe: Bool, data: Data)? {
        guard let buf = CMSampleBufferGetDataBuffer(sb), let fmt = CMSampleBufferGetFormatDescription(sb) else { return nil }
        let atts = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[CFString: Any]]
        let keyframe = !(atts?.first?[kCMSampleAttachmentKey_NotSync] as? Bool ?? false)
        var nalLen: Int32 = 4, psCount = 0, paramSets: [Data] = []
        guard CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fmt, parameterSetIndex: 0, parameterSetPointerOut: nil, parameterSetSizeOut: nil, parameterSetCountOut: &psCount, nalUnitHeaderLengthOut: &nalLen) == noErr else { return nil }
        if keyframe {
            for i in 0..<psCount {
                var p: UnsafePointer<UInt8>?, n = 0
                if CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fmt, parameterSetIndex: i, parameterSetPointerOut: &p, parameterSetSizeOut: &n, parameterSetCountOut: nil, nalUnitHeaderLengthOut: nil) == noErr, let p {
                    paramSets.append(Data(bytes: p, count: n))
                }
            }
        }
        let total = CMBlockBufferGetDataLength(buf)
        var raw = Data(count: total)
        let copyStatus = raw.withUnsafeMutableBytes { dst in
            guard let base = dst.baseAddress else { return kCMBlockBufferBadLengthParameterErr }
            return CMBlockBufferCopyDataBytes(buf, atOffset: 0, dataLength: total, destination: base)
        }
        guard copyStatus == kCMBlockBufferNoErr else { return nil }
        guard let au = try? AnnexB.accessUnit(fromAVCC: raw, nalLengthSize: Int(nalLen), parameterSets: paramSets, isKeyframe: keyframe) else { return nil }
        return (Int64(CMSampleBufferGetPresentationTimeStamp(sb).seconds * 1e9), keyframe, au)
    }
}
