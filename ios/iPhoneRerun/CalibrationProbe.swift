#if DEBUG
import AVFoundation
import Foundation
import Synchronization
import simd

/// Throwaway on-device dump of full dual-wide constituent calibration data.
/// Each successful constituent result is one stdout line prefixed `CALPROBE `.
final class CalibrationProbe: NSObject, AVCapturePhotoCaptureDelegate,
    @unchecked Sendable {
    private struct State: ~Copyable {
        var continuation: CheckedContinuation<Void, Never>?
        var expectedCount = 0
        var receivedCount = 0
        var gdcEnabled = false
        var gdcSupported = false
    }

    private enum ProbeError: Error {
        case dualWideUnavailable
        case cannotAddInput
        case cannotAddOutput
        case constituentDeliveryUnavailable
        case calibrationDeliveryUnavailable
    }

    private let queue = DispatchQueue(label: "com.emve.iphonererun.calibration-probe")
    private let state = Mutex(State())
    private var session: AVCaptureSession?

    static func isLaunchMode() -> Bool {
        ProcessInfo.processInfo.arguments.contains("--calibration-probe")
    }

    func run() async {
        let granted = await AVCaptureDevice.requestAccess(for: .video)
        guard granted else {
            print("CALPROBE ERROR camera permission denied")
            print("CALPROBE DONE")
            return
        }
        for gdcEnabled in [true, false] {
            await capture(gdcEnabled: gdcEnabled)
        }
        print("CALPROBE DONE")
    }

    private func capture(gdcEnabled: Bool) async {
        await withCheckedContinuation { continuation in
            state.withLock { state in
                state.continuation = continuation
                state.expectedCount = 0
                state.receivedCount = 0
                state.gdcEnabled = gdcEnabled
                state.gdcSupported = false
            }
            queue.async { self.startLocked(gdcEnabled: gdcEnabled) }
        }
    }

    private func startLocked(gdcEnabled: Bool) {
        do {
            guard let device = AVCaptureDevice.default(
                .builtInDualWideCamera, for: .video, position: .back
            ) else { throw ProbeError.dualWideUnavailable }

            let gdcSupported = device.isGeometricDistortionCorrectionSupported
            if gdcSupported {
                try device.lockForConfiguration()
                device.isGeometricDistortionCorrectionEnabled = gdcEnabled
                device.unlockForConfiguration()
            }

            let captureSession = AVCaptureSession()
            let output = AVCapturePhotoOutput()
            output.isContentAwareDistortionCorrectionEnabled = false
            let input = try AVCaptureDeviceInput(device: device)
            captureSession.beginConfiguration()
            captureSession.sessionPreset = .photo
            guard captureSession.canAddInput(input) else { throw ProbeError.cannotAddInput }
            captureSession.addInput(input)
            guard captureSession.canAddOutput(output) else { throw ProbeError.cannotAddOutput }
            captureSession.addOutput(output)
            captureSession.commitConfiguration()

            if output.isVirtualDeviceConstituentPhotoDeliverySupported {
                output.isVirtualDeviceConstituentPhotoDeliveryEnabled = true
            }
            session = captureSession
            captureSession.startRunning()

            // These flags can read false until the session is running.
            if output.isVirtualDeviceConstituentPhotoDeliverySupported,
               !output.isVirtualDeviceConstituentPhotoDeliveryEnabled {
                output.isVirtualDeviceConstituentPhotoDeliveryEnabled = true
            }
            guard output.isVirtualDeviceConstituentPhotoDeliverySupported,
                  output.isVirtualDeviceConstituentPhotoDeliveryEnabled else {
                throw ProbeError.constituentDeliveryUnavailable
            }
            guard output.isCameraCalibrationDataDeliverySupported else {
                throw ProbeError.calibrationDeliveryUnavailable
            }

            let constituents = device.constituentDevices.filter {
                $0.deviceType == .builtInWideAngleCamera
                    || $0.deviceType == .builtInUltraWideCamera
            }
            state.withLock { state in
                state.expectedCount = constituents.count
                state.gdcSupported = gdcSupported
            }
            let settings = AVCapturePhotoSettings()
            settings.virtualDeviceConstituentPhotoDeliveryEnabledDevices = constituents
            settings.isCameraCalibrationDataDeliveryEnabled = true
            output.capturePhoto(with: settings, delegate: self)
            queue.asyncAfter(deadline: .now() + 10) { self.timeout() }
        } catch {
            print("CALPROBE ERROR gdc_enabled=\(gdcEnabled) setup=\(error)")
            finish()
        }
    }

    func photoOutput(
        _ output: AVCapturePhotoOutput,
        didFinishProcessingPhoto photo: AVCapturePhoto,
        error: Error?
    ) {
        let snapshot = state.withLock {
            ($0.gdcEnabled, $0.gdcSupported, $0.expectedCount)
        }
        if let error {
            print(
                "CALPROBE ERROR gdc_enabled=\(snapshot.0) source=\(photo.sourceDeviceType?.rawValue ?? "unknown") processing=\(error)"
            )
        } else if let calibration = photo.cameraCalibrationData {
            printCalibration(
                calibration,
                sourceDeviceType: photo.sourceDeviceType,
                gdcEnabled: snapshot.0,
                gdcSupported: snapshot.1
            )
        } else {
            print(
                "CALPROBE ERROR gdc_enabled=\(snapshot.0) source=\(photo.sourceDeviceType?.rawValue ?? "unknown") missing calibration"
            )
        }

        let complete = state.withLock { state in
            state.receivedCount += 1
            return state.receivedCount >= state.expectedCount
        }
        if complete { finish() }
    }

    private func timeout() {
        let snapshot = state.withLock {
            ($0.gdcEnabled, $0.receivedCount, $0.expectedCount, $0.continuation != nil)
        }
        guard snapshot.3 else { return }
        print(
            "CALPROBE ERROR gdc_enabled=\(snapshot.0) timeout received=\(snapshot.1) expected=\(snapshot.2)"
        )
        finish()
    }

    private func finish() {
        let continuation = state.withLock { state in
            let continuation = state.continuation
            state.continuation = nil
            return continuation
        }
        guard let continuation else { return }
        queue.async {
            self.session?.stopRunning()
            self.session = nil
            continuation.resume()
        }
    }

    private func printCalibration(
        _ calibration: AVCameraCalibrationData,
        sourceDeviceType: AVCaptureDevice.DeviceType?,
        gdcEnabled: Bool,
        gdcSupported: Bool
    ) {
        let matrix = calibration.intrinsicMatrix
        // simd matrices are column-major. This explicitly emits mathematical
        // rows: [m00,m01,m02, m10,m11,m12, m20,m21,m22].
        let rowMajorMatrix: [Double] = [
            Double(matrix.columns.0.x), Double(matrix.columns.1.x), Double(matrix.columns.2.x),
            Double(matrix.columns.0.y), Double(matrix.columns.1.y), Double(matrix.columns.2.y),
            Double(matrix.columns.0.z), Double(matrix.columns.1.z), Double(matrix.columns.2.z),
        ]
        let dimensions = calibration.intrinsicMatrixReferenceDimensions
        let center = calibration.lensDistortionCenter
        let payload: [String: Any] = [
            "gdc_enabled": gdcEnabled,
            "gdc_supported": gdcSupported,
            "device_type": deviceName(sourceDeviceType),
            "intrinsicMatrix": rowMajorMatrix,
            "intrinsicMatrixLayout": "row-major",
            "intrinsicMatrixReferenceDimensions": [
                Double(dimensions.width), Double(dimensions.height),
            ],
            "pixelSize": Double(calibration.pixelSize),
            "lensDistortionCenter": [Double(center.x), Double(center.y)],
            "lensDistortionLookupTable": decodeFloat32(calibration.lensDistortionLookupTable),
            "inverseLensDistortionLookupTable": decodeFloat32(
                calibration.inverseLensDistortionLookupTable
            ),
        ]
        do {
            let data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
            guard let json = String(data: data, encoding: .utf8) else {
                print("CALPROBE ERROR could not encode JSON as UTF-8")
                return
            }
            print("CALPROBE \(json)")
        } catch {
            print("CALPROBE ERROR JSON serialization failed: \(error)")
        }
    }

    private func decodeFloat32(_ data: Data?) -> [Double] {
        guard let data else { return [] }
        let byteCount = MemoryLayout<Float32>.size
        guard data.count.isMultiple(of: byteCount) else {
            print("CALPROBE ERROR malformed Float32 LUT byte_count=\(data.count)")
            return []
        }
        return data.withUnsafeBytes { bytes in
            (0..<(data.count / byteCount)).map { index in
                Double(
                    bytes.loadUnaligned(
                        fromByteOffset: index * byteCount,
                        as: Float32.self
                    )
                )
            }
        }
    }

    private func deviceName(_ deviceType: AVCaptureDevice.DeviceType?) -> String {
        switch deviceType {
        case .builtInWideAngleCamera: "wide"
        case .builtInUltraWideCamera: "ultrawide"
        case let .some(deviceType): deviceType.rawValue
        case nil: "unknown"
        }
    }
}
#endif
