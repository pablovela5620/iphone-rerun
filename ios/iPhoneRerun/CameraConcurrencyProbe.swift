#if DEBUG
import ARKit
import AVFoundation
import CoreMedia
import Foundation
import simd
import Synchronization

/// On-device evidence gathering for V4.5 dual-camera capture: can an
/// ultra-wide capture session coexist with ARKit? Every finding is logged
/// with a "probe:" prefix; nothing here ships in release builds.
final class CameraConcurrencyProbe: NSObject, ARSessionDelegate,
    AVCaptureVideoDataOutputSampleBufferDelegate, @unchecked Sendable {
    enum Mode: String {
        case inventory
        case arkitThenUltrawide = "arkit-then-ultrawide"
        case ultrawideThenArkit = "ultrawide-then-arkit"
    }

    private struct Counts {
        var arkit = 0
        var single = 0
        var intrinsicsLogged: Set<ObjectIdentifier> = []
    }

    private let queue = DispatchQueue(label: "com.emve.iphonererun.camera-probe")
    private let counts = Mutex(Counts())
    private var observers: [NSObjectProtocol] = []
    private var arSession: ARSession?
    private var captureSession: AVCaptureSession?

    static func launchMode() -> Mode? {
        let arguments = ProcessInfo.processInfo.arguments
        guard let index = arguments.firstIndex(of: "--camera-probe"),
              index + 1 < arguments.count else { return nil }
        return Mode(rawValue: arguments[index + 1])
    }

    func run(mode: Mode) async {
        let granted = await AVCaptureDevice.requestAccess(for: .video)
        appLog.info("probe: camera permission granted=\(granted)")
        guard granted else { return }
        logInventory()
        switch mode {
        case .inventory:
            break
        case .arkitThenUltrawide:
            await runArkitPlusUltrawide(arkitFirst: true)
        case .ultrawideThenArkit:
            await runArkitPlusUltrawide(arkitFirst: false)
        }
        appLog.info("probe: done mode=\(mode.rawValue)")
    }

    // MARK: - Inventory

    private func logInventory() {
        appLog.info(
            "probe: isMultiCamSupported=\(AVCaptureMultiCamSession.isMultiCamSupported)"
        )
        let discovery = AVCaptureDevice.DiscoverySession(
            deviceTypes: [
                .builtInWideAngleCamera, .builtInUltraWideCamera,
                .builtInDualWideCamera, .builtInLiDARDepthCamera,
            ],
            mediaType: .video,
            position: .back
        )
        for device in discovery.devices {
            appLog.info(
                "probe: device type=\(device.deviceType.rawValue) virtual=\(device.isVirtualDevice) constituents=\(device.constituentDevices.map(\.deviceType.rawValue))"
            )
            for format in device.formats where format.isMultiCamSupported {
                let size = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
                let fps = format.videoSupportedFrameRateRanges
                    .map { "\(Int($0.minFrameRate))-\(Int($0.maxFrameRate))" }
                    .joined(separator: ",")
                let depthSizes = format.supportedDepthDataFormats.map { depth in
                    let dims = CMVideoFormatDescriptionGetDimensions(depth.formatDescription)
                    return "\(dims.width)x\(dims.height)"
                }.joined(separator: ",")
                appLog.info(
                    "probe: multicam-format \(device.deviceType.rawValue) \(size.width)x\(size.height) fps=\(fps) binned=\(format.isVideoBinned) depth=[\(depthSizes)]"
                )
            }
        }
        for set in discovery.supportedMultiCamDeviceSets {
            let names = set.map(\.deviceType.rawValue).sorted().joined(separator: "+")
            appLog.info("probe: supported-multicam-set \(names)")
        }
        for format in ARWorldTrackingConfiguration.supportedVideoFormats {
            let size = format.imageResolution
            appLog.info(
                "probe: arkit-format \(Int(size.width))x\(Int(size.height))@\(format.framesPerSecond) device=\(format.captureDeviceType.rawValue)"
            )
        }
    }

    // MARK: - ARKit + plain ultrawide session

    private func runArkitPlusUltrawide(arkitFirst: Bool) async {
        do {
            if arkitFirst {
                startArkit()
                await waitForFrames(\.arkit, label: "arkit")
                try startUltrawideSession()
            } else {
                try startUltrawideSession()
                await waitForFrames(\.single, label: "ultrawide")
                startArkit()
            }
        } catch {
            appLog.error("probe: setup failed: \(error)")
            return
        }
        await observeDeliveries(seconds: 10) { counts in
            [("arkit", counts.arkit), ("ultrawide", counts.single)]
        }
        captureSession?.stopRunning()
        arSession?.pause()
    }

    private func startArkit() {
        let configuration = ARWorldTrackingConfiguration()
        configuration.worldAlignment = .gravity
        let session = ARSession()
        session.delegateQueue = queue
        session.delegate = self
        arSession = session
        session.run(configuration)
        appLog.info("probe: arkit started")
    }

    private func startUltrawideSession() throws {
        enum ProbeError: Error { case noUltrawide, cannotAdd }
        guard let device = AVCaptureDevice.default(
            .builtInUltraWideCamera, for: .video, position: .back
        ) else { throw ProbeError.noUltrawide }
        let session = AVCaptureSession()
        session.sessionPreset = .hd1280x720
        observe(session, label: "ultrawide-session")
        let input = try AVCaptureDeviceInput(device: device)
        let output = CaptureSupport.videoDataOutput(delegate: self, queue: queue)
        guard session.canAddInput(input) else { throw ProbeError.cannotAdd }
        session.addInput(input)
        guard session.canAddOutput(output) else { throw ProbeError.cannotAdd }
        session.addOutput(output)
        captureSession = session
        queue.async { session.startRunning() }
        appLog.info("probe: ultrawide session startRunning requested")
    }

    // MARK: - Delivery observation

    /// Waits until a source has produced 10 frames, or 5 seconds pass.
    private func waitForFrames(
        _ counter: KeyPath<Counts, Int>, label: String
    ) async {
        for _ in 0..<50 {
            if counts.withLock({ $0[keyPath: counter] }) >= 10 {
                appLog.info("probe: \(label) delivering (10 frames)")
                return
            }
            try? await Task.sleep(for: .milliseconds(100))
        }
        appLog.error("probe: \(label) produced <10 frames in 5s")
    }

    /// Logs per-second frame deltas: a source that froze is visible as a
    /// zero delta even when its total is nonzero.
    private func observeDeliveries(
        seconds: Int,
        snapshot: @escaping (Counts) -> [(String, Int)]
    ) async {
        var previous: [String: Int] = [:]
        for second in 1...seconds {
            try? await Task.sleep(for: .seconds(1))
            let current = counts.withLock { snapshot($0) }
            let line = current.map { name, total in
                let delta = total - (previous[name] ?? 0)
                previous[name] = total
                return "\(name)=\(total)(+\(delta)/s)"
            }.joined(separator: " ")
            appLog.info("probe: t=\(second)s \(line)")
        }
    }

    private func observe(_ session: AVCaptureSession, label: String) {
        let center = NotificationCenter.default
        observers.append(center.addObserver(
            forName: AVCaptureSession.wasInterruptedNotification, object: session, queue: nil
        ) { notification in
            let raw = (notification.userInfo?[AVCaptureSessionInterruptionReasonKey] as? NSNumber)?
                .intValue
            appLog.error("probe: \(label) INTERRUPTED reason=\(raw.map(String.init) ?? "unknown")")
        })
        observers.append(center.addObserver(
            forName: AVCaptureSession.interruptionEndedNotification, object: session, queue: nil
        ) { _ in appLog.info("probe: \(label) interruption ended") })
        observers.append(center.addObserver(
            forName: AVCaptureSession.runtimeErrorNotification, object: session, queue: nil
        ) { notification in
            let error = notification.userInfo?[AVCaptureSessionErrorKey]
            appLog.error("probe: \(label) RUNTIME-ERROR \(String(describing: error))")
        })
        observers.append(center.addObserver(
            forName: AVCaptureSession.didStopRunningNotification, object: session, queue: nil
        ) { _ in appLog.error("probe: \(label) didStopRunning") })
        observers.append(center.addObserver(
            forName: AVCaptureSession.didStartRunningNotification, object: session, queue: nil
        ) { _ in appLog.info("probe: \(label) didStartRunning") })
    }

    // MARK: - Delegates

    func session(_ session: ARSession, didUpdate frame: ARFrame) {
        counts.withLock { $0.arkit += 1 }
    }

    func session(_ session: ARSession, didFailWithError error: Error) {
        appLog.error("probe: arkit FAILED \(error)")
    }

    func sessionWasInterrupted(_ session: ARSession) {
        appLog.error("probe: arkit INTERRUPTED")
    }

    func sessionInterruptionEnded(_ session: ARSession) {
        appLog.info("probe: arkit interruption ended")
    }

    func captureOutput(
        _ output: AVCaptureOutput,
        didOutput sampleBuffer: CMSampleBuffer,
        from connection: AVCaptureConnection
    ) {
        let identifier = ObjectIdentifier(output)
        counts.withLock { $0.single += 1 }
        let shouldLogIntrinsics = counts.withLock {
            $0.intrinsicsLogged.insert(identifier).inserted
        }
        if shouldLogIntrinsics,
           let attachment = CMGetAttachment(
               sampleBuffer,
               key: kCMSampleBufferAttachmentKey_CameraIntrinsicMatrix,
               attachmentModeOut: nil
           ) as? Data {
            let matrix = attachment.withUnsafeBytes { $0.load(as: matrix_float3x3.self) }
            appLog.info(
                "probe: intrinsics kind=single fx=\(matrix.columns.0.x) fy=\(matrix.columns.1.y) cx=\(matrix.columns.2.x) cy=\(matrix.columns.2.y)"
            )
        }
    }
}
#endif
