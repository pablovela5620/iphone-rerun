import AVFoundation
import Foundation

enum FrameCounterError: Error {
    case noUltraWideCamera
    case cannotAddInput
    case cannotAddOutput
    case timedOut(received: Int)
}

/// Briefly runs an ultra-wide capture session and counts delivered frames,
/// proving the camera pipeline works end-to-end on this device.
final class FrameCounter: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    private let session = AVCaptureSession()
    private let queue = DispatchQueue(label: "com.emve.iphonererun.framecounter")
    private var received = 0
    private var target = 0
    private var continuation: CheckedContinuation<Int, Error>?

    func countFrames(target: Int, timeoutSeconds: UInt64) async throws -> Int {
        guard let device = AVCaptureDevice.default(
            .builtInUltraWideCamera, for: .video, position: .back
        ) else {
            throw FrameCounterError.noUltraWideCamera
        }
        session.sessionPreset = .hd1280x720
        let input = try AVCaptureDeviceInput(device: device)
        guard session.canAddInput(input) else { throw FrameCounterError.cannotAddInput }
        session.addInput(input)

        let output = AVCaptureVideoDataOutput()
        output.setSampleBufferDelegate(self, queue: queue)
        guard session.canAddOutput(output) else { throw FrameCounterError.cannotAddOutput }
        session.addOutput(output)

        self.target = target
        defer {
            session.stopRunning()
        }
        return try await withThrowingTaskGroup(of: Int.self) { group in
            group.addTask {
                try await withCheckedThrowingContinuation { cont in
                    self.queue.async { self.continuation = cont }
                    self.session.startRunning()
                }
            }
            group.addTask { [queue] in
                try await Task.sleep(nanoseconds: timeoutSeconds * 1_000_000_000)
                let count = await withCheckedContinuation { cont in
                    queue.async { cont.resume(returning: self.received) }
                }
                throw FrameCounterError.timedOut(received: count)
            }
            guard let count = try await group.next() else {
                throw FrameCounterError.timedOut(received: 0)
            }
            group.cancelAll()
            return count
        }
    }

    func captureOutput(
        _ output: AVCaptureOutput,
        didOutput sampleBuffer: CMSampleBuffer,
        from connection: AVCaptureConnection
    ) {
        received += 1
        if received >= target, let cont = continuation {
            continuation = nil
            cont.resume(returning: received)
        }
    }
}
