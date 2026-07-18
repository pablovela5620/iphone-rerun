import AVFoundation
import CoreVideo

enum CaptureSupport {
    static func videoDataOutput(
        delegate: any AVCaptureVideoDataOutputSampleBufferDelegate,
        queue: DispatchQueue
    ) -> AVCaptureVideoDataOutput {
        let output = AVCaptureVideoDataOutput()
        output.videoSettings = [
            kCVPixelBufferPixelFormatTypeKey as String:
                kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ]
        output.alwaysDiscardsLateVideoFrames = true
        output.setSampleBufferDelegate(delegate, queue: queue)
        return output
    }
}
