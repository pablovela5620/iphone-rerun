import CoreMedia
import CoreVideo
import Foundation
import StreamCore
import Synchronization

/// A nonblocking, one-slot latest-frame bridge from capture to preview work.
/// Replacing an occupied slot unconditionally drops the older preview frame.
final class PreviewFrameHandoff: @unchecked Sendable {
    typealias Target = @Sendable (CMSampleBuffer) -> Void

    private struct PendingFrame: @unchecked Sendable {
        let imageBuffer: CVPixelBuffer
        let presentationTimeStamp: CMTime
        let target: Target
    }

    private let queue: DispatchQueue
    private let pending = Mutex<PendingFrame?>(nil)
    private let factory = PreviewSampleBufferFactory()
    private let logPrefix: String

    init(labelSuffix: String, logPrefix: String) {
        queue = DispatchQueue(
            label: "com.emve.iphonererun.preview-handoff.\(labelSuffix)",
            qos: .userInteractive
        )
        self.logPrefix = logPrefix
    }

    func submit(
        imageBuffer: CVPixelBuffer,
        presentationTimeStamp: CMTime,
        target: @escaping Target
    ) {
        let frame = PendingFrame(
            imageBuffer: imageBuffer,
            presentationTimeStamp: presentationTimeStamp,
            target: target
        )
        let shouldSchedule = pending.withLock { slot in
            let wasEmpty = slot == nil
            slot = frame
            return wasEmpty
        }
        guard shouldSchedule else { return }
        queue.async { [self] in drain() }
    }

    private func drain() {
        while let frame = pending.withLock({ slot in
            let frame = slot
            slot = nil
            return frame
        }) {
            do {
                let sampleBuffer = try factory.makeSampleBuffer(
                    imageBuffer: frame.imageBuffer,
                    presentationTimeStamp: frame.presentationTimeStamp
                )
                frame.target(sampleBuffer)
            } catch {
                appLog.error("\(logPrefix): preview sample creation failed: \(error)")
            }
        }
    }
}
