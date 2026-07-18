import CoreMedia
import CoreVideo
import Foundation
import StreamCore

/// Simulator-facing UI fixture: `--preview-demo` launches push animated
/// synthetic frames into the camera and depth PREVIEW LAYERS ONLY, so both
/// surfaces can be validated visually in the simulator without cameras. Nothing
/// here touches capture, encoding, recording, or streaming — these frames
/// are never sensor data and never leave the on-screen preview.
final class PreviewDemoSource: @unchecked Sendable {
    static var isRequested: Bool {
#if targetEnvironment(simulator)
        ProcessInfo.processInfo.arguments.contains("--preview-demo")
#else
        return false
#endif
    }

    private let factory = PreviewSampleBufferFactory()
    private let queue = DispatchQueue(label: "com.emve.iphonererun.preview-demo")
    private var timer: DispatchSourceTimer?
    private var handler: (@Sendable (CMSampleBuffer) -> Void)?
    private var depthHandler: (@Sendable (CMSampleBuffer) -> Void)?
    private let depthHandoff = LatestFrameHandoff<PackedDepthBuffer>.depthPreview(
        labelSuffix: "demo",
        onError: { appLog.error("preview demo: depth sample creation failed: \($0)") }
    )

    func start(
        enqueue: @escaping @Sendable (CMSampleBuffer) -> Void,
        depthEnqueue: @escaping @Sendable (CMSampleBuffer) -> Void
    ) {
        queue.async { [self] in
            handler = enqueue
            depthHandler = depthEnqueue
            guard timer == nil else { return }
            let factory = self.factory
            var frameIndex = 0
            let timer = DispatchSource.makeTimerSource(queue: queue)
            timer.schedule(deadline: .now(), repeating: .milliseconds(33))
            timer.setEventHandler { [weak self] in
                defer { frameIndex += 1 }
                guard let self,
                      let imageBuffer = Self.makeFrame(index: frameIndex),
                      let sample = try? factory.makeSampleBuffer(
                          imageBuffer: imageBuffer,
                          presentationTimeStamp: CMTime(
                              value: CMTimeValue(frameIndex),
                              timescale: 30
                          )
                      )
                else { return }
                self.handler?(sample)
                if let depthHandler = self.depthHandler {
                    self.depthHandoff.submit(
                        DepthPreviewDemoGenerator.makeFrame(index: frameIndex),
                        presentationTimeStamp: CMTime(
                            value: CMTimeValue(frameIndex),
                            timescale: 30
                        ),
                        target: depthHandler
                    )
                }
            }
            timer.resume()
            self.timer = timer
        }
    }

    func stop() {
        queue.async { [self] in
            timer?.setEventHandler {}
            timer?.cancel()
            timer = nil
            handler = nil
            depthHandler = nil
        }
    }

    /// Landscape 640x360 BGRA: blue-to-black vertical gradient (image top is
    /// the bright edge) with a sweeping white bar so animation is visible
    /// between two screenshots.
    private static func makeFrame(index: Int) -> CVPixelBuffer? {
        let width = 640
        let height = 360
        var pixelBuffer: CVPixelBuffer?
        let status = CVPixelBufferCreate(
            kCFAllocatorDefault,
            width,
            height,
            kCVPixelFormatType_32BGRA,
            [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary,
            &pixelBuffer
        )
        guard status == kCVReturnSuccess, let pixelBuffer else { return nil }
        CVPixelBufferLockBaseAddress(pixelBuffer, [])
        defer { CVPixelBufferUnlockBaseAddress(pixelBuffer, []) }
        guard let base = CVPixelBufferGetBaseAddress(pixelBuffer) else { return nil }
        let stride = CVPixelBufferGetBytesPerRow(pixelBuffer)
        let barCenter = (index * 6) % width
        for y in 0..<height {
            let row = base.advanced(by: y * stride).assumingMemoryBound(to: UInt8.self)
            let blue = UInt8(255 - (y * 255 / height))
            for x in 0..<width {
                let pixel = row.advanced(by: x * 4)
                let inBar = abs(x - barCenter) < 12
                pixel[0] = inBar ? 255 : blue
                pixel[1] = inBar ? 255 : 40
                pixel[2] = inBar ? 255 : 20
                pixel[3] = 255
            }
        }
        return pixelBuffer
    }
}
