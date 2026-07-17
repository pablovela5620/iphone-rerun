import CoreMedia
import CoreVideo
import Foundation
import StreamCore

/// A nonblocking, one-slot latest-frame bridge from capture to preview work.
/// Replacing an occupied slot unconditionally drops the older preview frame.
final class PreviewFrameHandoff: Sendable {
    typealias Target = @Sendable (CMSampleBuffer) -> Void

    private let handoff: LatestFrameHandoff<CVPixelBuffer>

    init(labelSuffix: String, logPrefix: String) {
        let factory = PreviewSampleBufferFactory()
        handoff = LatestFrameHandoff(
            label: "com.emve.iphonererun.preview-handoff.\(labelSuffix)",
            processor: { imageBuffer, timestamp in
                try factory.makeSampleBuffer(
                    imageBuffer: imageBuffer,
                    presentationTimeStamp: timestamp
                )
            },
            errorHandler: {
                appLog.error("\(logPrefix): preview sample creation failed: \($0)")
            }
        )
    }

    func submit(
        imageBuffer: CVPixelBuffer,
        presentationTimeStamp: CMTime,
        target: @escaping Target
    ) {
        handoff.submit(
            imageBuffer,
            presentationTimeStamp: presentationTimeStamp,
            target: target
        )
    }
}
