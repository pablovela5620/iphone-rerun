import ARKit
import AVFoundation
import CoreMedia
import Foundation
import simd
import Synchronization

/// On-device evidence gathering for V4.5 dual-camera capture: can an
/// ultra-wide capture session coexist with ARKit, and does a wide+ultrawide
/// AVCaptureMultiCamSession run within the hardware budget? Every finding is
/// logged with a "probe:" prefix; nothing here ships in normal capture.
final class CameraConcurrencyProbe: NSObject, ARSessionDelegate,
    AVCaptureVideoDataOutputSampleBufferDelegate, @unchecked Sendable {
    enum Mode: String {
        case inventory
        case arkitThenUltrawide = "arkit-then-ultrawide"
        case ultrawideThenArkit = "ultrawide-then-arkit"
        case multicam
    }

    private struct Counts {
        var arkit = 0
        var single = 0
        var multiWide = 0
        var multiUltra = 0
        var intrinsicsLogged: Set<ObjectIdentifier> = []
    }

    private enum Kind {
        case single, multiWide, multiUltra
    }

    private let queue = DispatchQueue(label: "com.emve.iphonererun.camera-probe")
    private let counts = Mutex(Counts())
    private let outputKinds = Mutex([ObjectIdentifier: Kind]())
    private var observers: [NSObjectProtocol] = []
    private var arSession: ARSession?
    private var captureSession: AVCaptureSession?
    private var multiCamSession: AVCaptureMultiCamSession?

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
        case .multicam:
            await runMultiCam()
        }
        appLog.info("probe: done mode=\(mode.rawValue)")
    }

    // MARK: - Inventory

    private func logInventory() {
        appLog.info(
            "probe: isMultiCamSupported=\(AVCaptureMultiCamSession.isMultiCamSupported)"
        )
        let discovery = AVCaptureDevice.DiscoverySession(
            deviceTypes: [.builtInWideAngleCamera, .builtInUltraWideCamera, .builtInDualWideCamera],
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
                appLog.info(
                    "probe: multicam-format \(device.deviceType.rawValue) \(size.width)x\(size.height) fps=\(fps) binned=\(format.isVideoBinned)"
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
        let output = makeVideoOutput(kind: .single)
        guard session.canAddInput(input) else { throw ProbeError.cannotAdd }
        session.addInput(input)
        guard session.canAddOutput(output) else { throw ProbeError.cannotAdd }
        session.addOutput(output)
        captureSession = session
        queue.async { session.startRunning() }
        appLog.info("probe: ultrawide session startRunning requested")
    }

    // MARK: - MultiCam wide + ultrawide

    private func runMultiCam() async {
        enum ProbeError: Error { case noDevice, noFormat, cannotAdd }
        do {
            guard let wide = AVCaptureDevice.default(
                .builtInWideAngleCamera, for: .video, position: .back
            ), let ultra = AVCaptureDevice.default(
                .builtInUltraWideCamera, for: .video, position: .back
            ) else { throw ProbeError.noDevice }

            let session = AVCaptureMultiCamSession()
            observe(session, label: "multicam-session")
            session.beginConfiguration()
            try addCamera(wide, kind: .multiWide, to: session)
            appLog.info(
                "probe: multicam after-wide hardwareCost=\(session.hardwareCost) pressureCost=\(session.systemPressureCost)"
            )
            try addCamera(ultra, kind: .multiUltra, to: session)
            appLog.info(
                "probe: multicam after-ultrawide hardwareCost=\(session.hardwareCost) pressureCost=\(session.systemPressureCost)"
            )
            session.commitConfiguration()
            guard session.hardwareCost <= 1.0 else {
                appLog.error("probe: multicam hardwareCost exceeds budget — not runnable")
                return
            }
            multiCamSession = session
            queue.async { session.startRunning() }
        } catch {
            appLog.error("probe: multicam setup failed: \(error)")
            return
        }
        await observeDeliveries(seconds: 10) { counts in
            [("wide", counts.multiWide), ("ultrawide", counts.multiUltra)]
        }
        if let session = multiCamSession {
            appLog.info(
                "probe: multicam final hardwareCost=\(session.hardwareCost) pressureCost=\(session.systemPressureCost) running=\(session.isRunning)"
            )
            session.stopRunning()
        }
    }

    private func addCamera(
        _ device: AVCaptureDevice,
        kind: Kind,
        to session: AVCaptureMultiCamSession
    ) throws {
        enum ProbeError: Error { case noFormat, cannotAdd }
        let target = device.formats.first { format in
            guard format.isMultiCamSupported else { return false }
            let size = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
            return size.width == 1280 && size.height == 720
                && format.videoSupportedFrameRateRanges.contains {
                    $0.minFrameRate <= 30 && 30 <= $0.maxFrameRate
                }
        }
        guard let format = target else { throw ProbeError.noFormat }
        try device.lockForConfiguration()
        device.activeFormat = format
        device.activeVideoMinFrameDuration = CMTime(value: 1, timescale: 30)
        device.activeVideoMaxFrameDuration = CMTime(value: 1, timescale: 30)
        device.unlockForConfiguration()

        let input = try AVCaptureDeviceInput(device: device)
        guard session.canAddInput(input) else { throw ProbeError.cannotAdd }
        session.addInputWithNoConnections(input)
        let output = makeVideoOutput(kind: kind)
        guard session.canAddOutput(output) else { throw ProbeError.cannotAdd }
        session.addOutputWithNoConnections(output)
        guard let port = input.ports(
            for: .video, sourceDeviceType: device.deviceType, sourceDevicePosition: .back
        ).first else { throw ProbeError.cannotAdd }
        let connection = AVCaptureConnection(inputPorts: [port], output: output)
        guard session.canAddConnection(connection) else { throw ProbeError.cannotAdd }
        session.addConnection(connection)
        if connection.isVideoStabilizationSupported {
            connection.preferredVideoStabilizationMode = .off
        }
        if connection.isCameraIntrinsicMatrixDeliverySupported {
            connection.isCameraIntrinsicMatrixDeliveryEnabled = true
        }
        appLog.info(
            "probe: multicam added \(device.deviceType.rawValue) intrinsics=\(connection.isCameraIntrinsicMatrixDeliveryEnabled)"
        )
    }

    private func makeVideoOutput(kind: Kind) -> AVCaptureVideoDataOutput {
        let output = AVCaptureVideoDataOutput()
        output.videoSettings = [
            kCVPixelBufferPixelFormatTypeKey as String:
                kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ]
        output.alwaysDiscardsLateVideoFrames = true
        output.setSampleBufferDelegate(self, queue: queue)
        outputKinds.withLock { $0[ObjectIdentifier(output)] = kind }
        return output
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
        let kind = outputKinds.withLock { $0[identifier] }
        counts.withLock { counts in
            switch kind {
            case .single: counts.single += 1
            case .multiWide: counts.multiWide += 1
            case .multiUltra: counts.multiUltra += 1
            case nil: break
            }
        }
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
                "probe: intrinsics kind=\(String(describing: kind)) fx=\(matrix.columns.0.x) fy=\(matrix.columns.1.y) cx=\(matrix.columns.2.x) cy=\(matrix.columns.2.y)"
            )
        }
    }
}
