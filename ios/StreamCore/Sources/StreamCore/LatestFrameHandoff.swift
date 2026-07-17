import CoreMedia
import CoreVideo
import Foundation
import Synchronization

/// A nonblocking, one-slot bridge that processes only the latest submitted frame.
public final class LatestFrameHandoff<Payload>: @unchecked Sendable {
    public typealias Target = @Sendable (CMSampleBuffer) -> Void
    public typealias Processor = @Sendable (Payload, CMTime) throws -> CMSampleBuffer
    public typealias ErrorHandler = @Sendable (Error) -> Void

    private struct PendingFrame: @unchecked Sendable {
        let payload: Payload
        let presentationTimeStamp: CMTime
        let target: Target
    }

    private let queue: DispatchQueue
    private let pending = Mutex<PendingFrame?>(nil)
    private let processor: Processor
    private let errorHandler: ErrorHandler

    public init(
        label: String,
        processor: @escaping Processor,
        errorHandler: @escaping ErrorHandler
    ) {
        queue = DispatchQueue(label: label, qos: .userInteractive)
        self.processor = processor
        self.errorHandler = errorHandler
    }

    public func submit(
        _ payload: Payload,
        presentationTimeStamp: CMTime,
        target: @escaping Target
    ) {
        let frame = PendingFrame(
            payload: payload,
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
                frame.target(try processor(frame.payload, frame.presentationTimeStamp))
            } catch {
                errorHandler(error)
            }
        }
    }
}

public extension LatestFrameHandoff where Payload == CVPixelBuffer {
    static func cameraPreview(
        labelSuffix: String,
        onError: @escaping ErrorHandler
    ) -> LatestFrameHandoff<CVPixelBuffer> {
        let factory = PreviewSampleBufferFactory()
        return LatestFrameHandoff(
            label: "com.emve.iphonererun.preview-handoff.\(labelSuffix)",
            processor: { imageBuffer, timestamp in
                try factory.makeSampleBuffer(
                    imageBuffer: imageBuffer,
                    presentationTimeStamp: timestamp
                )
            },
            errorHandler: onError
        )
    }
}

public extension LatestFrameHandoff where Payload == PackedDepthBuffer {
    static func depthPreview(
        labelSuffix: String,
        onError: @escaping ErrorHandler
    ) -> LatestFrameHandoff<PackedDepthBuffer> {
        let colorizer = DepthPreviewColorizer()
        let factory = PreviewSampleBufferFactory()
        return LatestFrameHandoff(
            label: "com.emve.iphonererun.depth-preview-handoff.\(labelSuffix)",
            processor: { depth, timestamp in
                try factory.makeSampleBuffer(
                    imageBuffer: colorizer.colorize(depth),
                    presentationTimeStamp: timestamp
                )
            },
            errorHandler: onError
        )
    }
}
