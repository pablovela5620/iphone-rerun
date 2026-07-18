import CoreGraphics
import CoreMedia
import CoreVideo
import Foundation
import Synchronization

public enum PreviewInterfaceOrientation: Sendable {
    case portrait
    case landscapeRight
    case landscapeLeft
    case portraitUpsideDown

    public var rotationRadians: CGFloat {
        switch self {
        case .portrait: .pi / 2
        case .landscapeRight: 0
        case .landscapeLeft: .pi
        case .portraitUpsideDown: -.pi / 2
        }
    }
}

public enum PreviewSampleBufferError: Error {
    case formatDescription(OSStatus)
    case sampleBuffer(OSStatus)
    case missingAttachments
}

/// Converts image buffers to immediately-displayable samples while retaining
/// a format description only while CoreMedia says it matches the image buffer.
public final class PreviewSampleBufferFactory: Sendable {
    private let cachedFormat = Mutex<CMVideoFormatDescription?>(nil)

    public var cachedFormatDescription: CMVideoFormatDescription? {
        cachedFormat.withLock { $0 }
    }

    public init() {}

    public func makeSampleBuffer(
        imageBuffer: CVPixelBuffer,
        presentationTimeStamp: CMTime
    ) throws -> CMSampleBuffer {
        let format = try cachedFormat.withLock { cached -> CMVideoFormatDescription in
            if let cached,
               CMVideoFormatDescriptionMatchesImageBuffer(cached, imageBuffer: imageBuffer) {
                return cached
            }
            var replacement: CMVideoFormatDescription?
            let status = CMVideoFormatDescriptionCreateForImageBuffer(
                allocator: kCFAllocatorDefault,
                imageBuffer: imageBuffer,
                formatDescriptionOut: &replacement
            )
            guard status == noErr, let replacement else {
                throw PreviewSampleBufferError.formatDescription(status)
            }
            cached = replacement
            return replacement
        }

        var timing = CMSampleTimingInfo(
            duration: .invalid,
            presentationTimeStamp: presentationTimeStamp,
            decodeTimeStamp: .invalid
        )
        var sampleBuffer: CMSampleBuffer?
        let status = CMSampleBufferCreateReadyWithImageBuffer(
            allocator: kCFAllocatorDefault,
            imageBuffer: imageBuffer,
            formatDescription: format,
            sampleTiming: &timing,
            sampleBufferOut: &sampleBuffer
        )
        guard status == noErr, let sampleBuffer else {
            throw PreviewSampleBufferError.sampleBuffer(status)
        }
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(
            sampleBuffer,
            createIfNecessary: true
        ) as? [NSMutableDictionary], let first = attachments.first else {
            throw PreviewSampleBufferError.missingAttachments
        }
        first[kCMSampleAttachmentKey_DisplayImmediately] = true
        return sampleBuffer
    }
}
