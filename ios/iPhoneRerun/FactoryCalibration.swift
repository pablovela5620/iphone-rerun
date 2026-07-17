import AVFoundation
import Foundation
import Synchronization
import simd

actor FactoryCalibrationCache {
    private var task: Task<[Float]?, Never>?

    func value() async -> [Float]? {
        if let task { return await task.value }
        let task = Task { await FactoryCalibrationFetcher().fetch() }
        self.task = task
        return await task.value
    }
}

/// Fetches the dual-wide virtual device's constituent calibration while its
/// photo session is running. A nil result is cached and reported truthfully.
private final class FactoryCalibrationFetcher: NSObject,
    AVCapturePhotoCaptureDelegate, @unchecked Sendable {
    private struct State: ~Copyable {
        var continuation: CheckedContinuation<[Float]?, Never>?
        var expectedCount = 0
        var receivedCount = 0
        var ultraWideExtrinsic: [Float]?
    }

    private let queue = DispatchQueue(label: "com.emve.iphonererun.factory-calibration")
    private let state = Mutex(State())
    private var session: AVCaptureSession?

    func fetch() async -> [Float]? {
        await withCheckedContinuation { continuation in
            state.withLock { $0.continuation = continuation }
            queue.async { self.startLocked() }
        }
    }

    private func startLocked() {
        do {
            guard let device = AVCaptureDevice.default(
                .builtInDualWideCamera, for: .video, position: .back
            ) else {
                appLog.error("multicam: factory calibration dual-wide camera unavailable")
                finish(nil)
                return
            }

            let session = AVCaptureSession()
            let output = AVCapturePhotoOutput()
            if device.isGeometricDistortionCorrectionSupported {
                try device.lockForConfiguration()
                device.isGeometricDistortionCorrectionEnabled = false
                device.unlockForConfiguration()
            }
            output.isContentAwareDistortionCorrectionEnabled = false

            let input = try AVCaptureDeviceInput(device: device)
            session.beginConfiguration()
            session.sessionPreset = .photo
            guard session.canAddInput(input) else {
                appLog.error("multicam: factory calibration cannot add dual-wide input")
                finish(nil)
                return
            }
            session.addInput(input)
            guard session.canAddOutput(output) else {
                appLog.error("multicam: factory calibration cannot add photo output")
                finish(nil)
                return
            }
            session.addOutput(output)
            session.commitConfiguration()

            if output.isVirtualDeviceConstituentPhotoDeliverySupported {
                output.isVirtualDeviceConstituentPhotoDeliveryEnabled = true
            }
            self.session = session
            session.startRunning()
            if output.isVirtualDeviceConstituentPhotoDeliverySupported,
               !output.isVirtualDeviceConstituentPhotoDeliveryEnabled {
                output.isVirtualDeviceConstituentPhotoDeliveryEnabled = true
            }

            guard output.isVirtualDeviceConstituentPhotoDeliverySupported,
                  output.isVirtualDeviceConstituentPhotoDeliveryEnabled,
                  output.isCameraCalibrationDataDeliverySupported else {
                appLog.error(
                    "multicam: factory calibration unsupported after startRunning (constituent=\(output.isVirtualDeviceConstituentPhotoDeliverySupported) enabled=\(output.isVirtualDeviceConstituentPhotoDeliveryEnabled) calibration=\(output.isCameraCalibrationDataDeliverySupported))"
                )
                finish(nil)
                return
            }

            let expectedCount = device.constituentDevices.count
            state.withLock { $0.expectedCount = expectedCount }
            let settings = AVCapturePhotoSettings()
            settings.virtualDeviceConstituentPhotoDeliveryEnabledDevices = device.constituentDevices
            settings.isCameraCalibrationDataDeliveryEnabled = true
            output.capturePhoto(with: settings, delegate: self)
            queue.asyncAfter(deadline: .now() + 10) { self.timeout() }
        } catch {
            appLog.error("multicam: factory calibration setup failed: \(error)")
            finish(nil)
        }
    }

    func photoOutput(
        _ output: AVCapturePhotoOutput,
        didFinishProcessingPhoto photo: AVCapturePhoto,
        error: Error?
    ) {
        if let error {
            appLog.error(
                "multicam: factory calibration photo source=\(photo.sourceDeviceType?.rawValue ?? "unknown") error=\(error)"
            )
        }
        let extrinsic = photo.sourceDeviceType == .builtInUltraWideCamera
            ? photo.cameraCalibrationData.map { Self.parentFromCamera($0.extrinsicMatrix) }
            : nil
        let result = state.withLock { state -> ([Float]?, Bool, Int, Int) in
            state.receivedCount += 1
            if let extrinsic { state.ultraWideExtrinsic = extrinsic }
            return (
                state.ultraWideExtrinsic,
                state.receivedCount >= state.expectedCount,
                state.receivedCount,
                state.expectedCount
            )
        }
        guard result.1 else { return }
        appLog.info(
            "multicam: factory calibration received constituent photos=\(result.2)/\(result.3) ultrawideExtrinsic=\(result.0 != nil)"
        )
        finish(result.0)
    }

    private func timeout() {
        let snapshot = state.withLock {
            ($0.ultraWideExtrinsic, $0.receivedCount, $0.expectedCount, $0.continuation != nil)
        }
        guard snapshot.3 else { return }
        appLog.error(
            "multicam: factory calibration timed out received=\(snapshot.1) expected=\(snapshot.2)"
        )
        finish(snapshot.0)
    }

    private func finish(_ extrinsic: [Float]?) {
        let continuation = state.withLock { state in
            let continuation = state.continuation
            state.continuation = nil
            return continuation
        }
        guard let continuation else { return }
        queue.async {
            self.session?.stopRunning()
            self.session = nil
            continuation.resume(returning: extrinsic)
        }
    }

    private static func parentFromCamera(_ matrix: matrix_float4x3) -> [Float] {
        [
            matrix.columns.0.x, matrix.columns.0.y, matrix.columns.0.z, 0,
            matrix.columns.1.x, matrix.columns.1.y, matrix.columns.1.z, 0,
            matrix.columns.2.x, matrix.columns.2.y, matrix.columns.2.z, 0,
            matrix.columns.3.x / 1_000,
            matrix.columns.3.y / 1_000,
            matrix.columns.3.z / 1_000,
            1,
        ]
    }
}
