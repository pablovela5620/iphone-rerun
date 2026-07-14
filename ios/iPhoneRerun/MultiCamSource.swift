import AVFoundation
import Foundation
import SensorProto
import StreamCore
import Synchronization
import simd

enum MultiCamSourceError: LocalizedError {
    case unsupported
    case noCamera(String)
    case noSupportedFormat(String)
    case cannotAdd(String)
    case hardwareCost(Float)

    var errorDescription: String? {
        switch self {
        case .unsupported:
            "dual-camera capture requires AVCaptureMultiCamSession support"
        case .noCamera(let name):
            "dual-camera capture could not find the rear \(name) camera"
        case .noSupportedFormat(let name):
            "rear \(name) camera has no MultiCam-supported 1280x720@30 format"
        case .cannotAdd(let component):
            "dual-camera capture could not add \(component)"
        case .hardwareCost(let cost):
            "dual-camera capture hardware cost \(cost) exceeds the runnable limit of 1.0"
        }
    }
}

/// Simultaneous rear wide and ultra-wide capture with independent H.264
/// encoders. Both outputs and encoders run on one serial queue.
final class MultiCamSource: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate,
    @unchecked Sendable {
    typealias EncodedSampleCallback = @Sendable (
        _ streamID: String, _ ptsNs: Int64, _ keyframe: Bool,
        _ codecConfigID: UInt32, _ data: Data
    ) -> Void

    private struct Callbacks: ~Copyable {
        var encodedSample: EncodedSampleCallback?
        var counters: (@Sendable (Int) -> Void)?
        var error: (@Sendable (String) -> Void)?
    }

    private struct FirstFrameIntrinsics: Sendable {
        let fx: Float
        let fy: Float
        let cx: Float
        let cy: Float
        let width: UInt32
        let height: UInt32

        var proto: IphoneRerun_V1_CameraIntrinsics {
            var value = IphoneRerun_V1_CameraIntrinsics()
            value.fx = Double(fx)
            value.fy = Double(fy)
            value.cx = Double(cx)
            value.cy = Double(cy)
            value.width = width
            value.height = height
            return value
        }
    }

    private enum CameraKind: Sendable {
        case wide
        case ultraWide

        var name: String {
            switch self {
            case .wide: "wide"
            case .ultraWide: "ultra-wide"
            }
        }

        var streamID: String {
            switch self {
            case .wide: NodeRuntimeStream.videoWide
            case .ultraWide: NodeRuntimeStream.videoUltraWide
            }
        }
    }

    private static let factoryCalibration = FactoryCalibrationCache()

    private let queue = DispatchQueue(label: "com.emve.iphonererun.multicam")
    private let callbacks = Mutex(Callbacks())
    private let codecConfigIDs: CodecConfigIDAllocator
    private var session: AVCaptureMultiCamSession?
    private var outputKinds: [ObjectIdentifier: CameraKind] = [:]
    private var observers: [NSObjectProtocol] = []
    private var wideEncoder: H264Encoder?
    private var ultraWideEncoder: H264Encoder?
    private var wideIntrinsics: FirstFrameIntrinsics?
    private var ultraWideIntrinsics: FirstFrameIntrinsics?
    private var ultraWideParentFromCamera: [Float] = []
    private var capturedCount = 0
    private var encodedCount = 0
    private var generation: UInt64 = 0
    private let calibrationRevision = Mutex<UInt32>(0)

    init(codecConfigIDs: CodecConfigIDAllocator) {
        self.codecConfigIDs = codecConfigIDs
    }

    var onEncodedSample: EncodedSampleCallback? {
        get { callbacks.withLock { $0.encodedSample } }
        set { callbacks.withLock { $0.encodedSample = newValue } }
    }
    var onCounters: (@Sendable (Int) -> Void)? {
        get { callbacks.withLock { $0.counters } }
        set { callbacks.withLock { $0.counters = newValue } }
    }
    var onError: (@Sendable (String) -> Void)? {
        get { callbacks.withLock { $0.error } }
        set { callbacks.withLock { $0.error = newValue } }
    }

    func start() async throws {
        guard AVCaptureMultiCamSession.isMultiCamSupported else {
            let error = MultiCamSourceError.unsupported
            callbacks.withLock { $0.error }?(error.localizedDescription)
            throw error
        }

        // The virtual-device photo session and MultiCam cannot run together.
        // Fetch once per process and wait for it to stop before MultiCam starts.
        let factoryExtrinsic = await Self.factoryCalibration.value()
        try await withCheckedThrowingContinuation { continuation in
            queue.async {
                do {
                    try self.startLocked(factoryExtrinsic: factoryExtrinsic)
                    continuation.resume()
                } catch {
                    let message = error.localizedDescription
                    appLog.error("multicam: start failed: \(message)")
                    self.callbacks.withLock { $0.error }?(message)
                    self.stopLocked()
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    func stop() async {
        await withCheckedContinuation { continuation in
            queue.async {
                self.stopLocked()
                continuation.resume()
            }
        }
    }

    func requestKeyframe() {
        queue.async {
            self.wideEncoder?.requestKeyframe()
            self.ultraWideEncoder?.requestKeyframe()
        }
    }

    func calibrations() async -> [IphoneRerun_V1_CameraCalibration] {
        for _ in 0..<50 {
            let values = await intrinsicsSnapshot()
            if let wide = values.0, let ultraWide = values.1 {
                return makeCalibrations(wide: wide, ultraWide: ultraWide, extrinsic: values.2)
            }
            do {
                try await Task.sleep(for: .milliseconds(100))
            } catch {
                return []
            }
        }
        appLog.error("multicam: calibration timed out waiting for first-frame intrinsics")
        return []
    }

    private func intrinsicsSnapshot() async -> (
        FirstFrameIntrinsics?, FirstFrameIntrinsics?, [Float]
    ) {
        await withCheckedContinuation { continuation in
            queue.async {
                continuation.resume(returning: (
                    self.wideIntrinsics,
                    self.ultraWideIntrinsics,
                    self.ultraWideParentFromCamera
                ))
            }
        }
    }

    private func makeCalibrations(
        wide: FirstFrameIntrinsics,
        ultraWide: FirstFrameIntrinsics,
        extrinsic: [Float]
    ) -> [IphoneRerun_V1_CameraCalibration] {
        let revision = calibrationRevision.withLock { value in
            precondition(value < UInt32.max, "calibration revision exhausted")
            value += 1
            return value
        }
        var wideCalibration = IphoneRerun_V1_CameraCalibration()
        wideCalibration.streamID = NodeRuntimeStream.videoWide
        wideCalibration.intrinsics = wide.proto
        wideCalibration.calibrationID = revision

        var ultraWideCalibration = IphoneRerun_V1_CameraCalibration()
        ultraWideCalibration.streamID = NodeRuntimeStream.videoUltraWide
        ultraWideCalibration.intrinsics = ultraWide.proto
        ultraWideCalibration.parentStreamID = NodeRuntimeStream.videoWide
        ultraWideCalibration.parentFromCamera = extrinsic
        ultraWideCalibration.calibrationID = revision
        return [wideCalibration, ultraWideCalibration]
    }

    private func startLocked(factoryExtrinsic: [Float]?) throws {
        guard session == nil else { return }
        generation &+= 1
        capturedCount = 0
        encodedCount = 0
        wideIntrinsics = nil
        ultraWideIntrinsics = nil
        ultraWideParentFromCamera = factoryExtrinsic ?? []

        guard let wide = AVCaptureDevice.default(
            .builtInWideAngleCamera, for: .video, position: .back
        ) else { throw MultiCamSourceError.noCamera("wide") }
        guard let ultraWide = AVCaptureDevice.default(
            .builtInUltraWideCamera, for: .video, position: .back
        ) else { throw MultiCamSourceError.noCamera("ultra-wide") }

        let session = AVCaptureMultiCamSession()
        session.beginConfiguration()
        try addCamera(wide, kind: .wide, to: session)
        try addCamera(ultraWide, kind: .ultraWide, to: session)
        session.commitConfiguration()
        guard session.hardwareCost <= 1.0 else {
            throw MultiCamSourceError.hardwareCost(session.hardwareCost)
        }

        observe(session)
        self.session = session
        session.startRunning()
        appLog.info(
            "multicam: started wide+ultra-wide 1280x720@30 hardwareCost=\(session.hardwareCost) pressureCost=\(session.systemPressureCost) factoryExtrinsic=\(factoryExtrinsic != nil)"
        )
    }

    private func addCamera(
        _ device: AVCaptureDevice,
        kind: CameraKind,
        to session: AVCaptureMultiCamSession
    ) throws {
        guard let format = Self.format1280x720At30(for: device) else {
            throw MultiCamSourceError.noSupportedFormat(kind.name)
        }
        try device.lockForConfiguration()
        device.activeFormat = format
        device.activeVideoMinFrameDuration = CMTime(value: 1, timescale: 30)
        device.activeVideoMaxFrameDuration = CMTime(value: 1, timescale: 30)
        device.unlockForConfiguration()

        let input = try AVCaptureDeviceInput(device: device)
        guard session.canAddInput(input) else {
            throw MultiCamSourceError.cannotAdd("\(kind.name) input")
        }
        session.addInputWithNoConnections(input)

        let output = CaptureSupport.videoDataOutput(delegate: self, queue: queue)
        guard session.canAddOutput(output) else {
            throw MultiCamSourceError.cannotAdd("\(kind.name) output")
        }
        session.addOutputWithNoConnections(output)

        guard let port = input.ports(
            for: .video,
            sourceDeviceType: device.deviceType,
            sourceDevicePosition: .back
        ).first else {
            throw MultiCamSourceError.cannotAdd("\(kind.name) video port")
        }
        let connection = AVCaptureConnection(inputPorts: [port], output: output)
        guard session.canAddConnection(connection) else {
            throw MultiCamSourceError.cannotAdd("\(kind.name) connection")
        }
        session.addConnection(connection)
        if connection.isVideoStabilizationSupported {
            connection.preferredVideoStabilizationMode = .off
        }
        if connection.isCameraIntrinsicMatrixDeliverySupported {
            connection.isCameraIntrinsicMatrixDeliveryEnabled = true
        }
        outputKinds[ObjectIdentifier(output)] = kind
        appLog.info(
            "multicam: configured \(kind.name) intrinsics=\(connection.isCameraIntrinsicMatrixDeliveryEnabled)"
        )
    }

    private static func format1280x720At30(
        for device: AVCaptureDevice
    ) -> AVCaptureDevice.Format? {
        device.formats.first { format in
            guard format.isMultiCamSupported else { return false }
            let dimensions = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
            return dimensions.width == 1_280 && dimensions.height == 720
                && format.videoSupportedFrameRateRanges.contains {
                    $0.minFrameRate <= 30 && 30 <= $0.maxFrameRate
                }
        }
    }

    private func stopLocked() {
        generation &+= 1
        removeObservers()
        wideEncoder?.invalidate()
        wideEncoder = nil
        ultraWideEncoder?.invalidate()
        ultraWideEncoder = nil
        session?.stopRunning()
        session = nil
        outputKinds.removeAll()
        appLog.info(
            "multicam: stopped (captured=\(capturedCount) encoded=\(encodedCount))"
        )
    }

    private func observe(_ session: AVCaptureMultiCamSession) {
        let center = NotificationCenter.default
        observers.append(center.addObserver(
            forName: AVCaptureSession.wasInterruptedNotification,
            object: session,
            queue: nil
        ) { [weak self, weak session] notification in
            let reason = (notification.userInfo?[AVCaptureSessionInterruptionReasonKey] as? NSNumber)?
                .intValue
            self?.queue.async {
                guard let self, session === self.session else { return }
                self.failLocked(
                    "session interrupted (reason=\(reason.map(String.init) ?? "unknown"))"
                )
            }
        })
        observers.append(center.addObserver(
            forName: AVCaptureSession.runtimeErrorNotification,
            object: session,
            queue: nil
        ) { [weak self, weak session] notification in
            let error = notification.userInfo?[AVCaptureSessionErrorKey]
            self?.queue.async {
                guard let self, session === self.session else { return }
                self.failLocked("session runtime error: \(String(describing: error))")
            }
        })
    }

    private func removeObservers() {
        let center = NotificationCenter.default
        for observer in observers { center.removeObserver(observer) }
        observers.removeAll()
    }

    private func failLocked(_ message: String) {
        appLog.error("multicam: \(message)")
        stopLocked()
        callbacks.withLock { $0.error }?(message)
    }

    func captureOutput(
        _ output: AVCaptureOutput,
        didOutput sampleBuffer: CMSampleBuffer,
        from connection: AVCaptureConnection
    ) {
        guard let kind = outputKinds[ObjectIdentifier(output)],
              let imageBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        captureFirstIntrinsics(sampleBuffer, imageBuffer: imageBuffer, kind: kind)

        do {
            let encoder = try encoder(for: kind, imageBuffer: imageBuffer)
            capturedCount += 1
            let streamID = kind.streamID
            encoder.encode(
                imageBuffer: imageBuffer,
                presentationTimeStamp: CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
            ) { [weak self] generation, ptsNs, keyframe, codecConfigID, data in
                guard let self, generation == self.generation else { return }
                self.encodedCount += 1
                self.callbacks.withLock { $0.encodedSample }?(
                    streamID, ptsNs, keyframe, codecConfigID, data
                )
            }
            if capturedCount % 150 == 0 {
                callbacks.withLock { $0.counters }?(capturedCount)
            }
        } catch {
            failLocked("\(kind.name) encoder creation failed: \(error)")
        }
    }

    private func encoder(
        for kind: CameraKind,
        imageBuffer: CVImageBuffer
    ) throws -> H264Encoder {
        switch kind {
        case .wide:
            if let wideEncoder { return wideEncoder }
        case .ultraWide:
            if let ultraWideEncoder { return ultraWideEncoder }
        }

        let encoder = try H264Encoder.forImageBuffer(
            imageBuffer,
            generation: generation,
            codecConfigID: codecConfigIDs.allocate(),
            callbackQueue: queue
        )
        switch kind {
        case .wide: wideEncoder = encoder
        case .ultraWide: ultraWideEncoder = encoder
        }
        return encoder
    }

    private func captureFirstIntrinsics(
        _ sampleBuffer: CMSampleBuffer,
        imageBuffer: CVImageBuffer,
        kind: CameraKind
    ) {
        switch kind {
        case .wide where wideIntrinsics != nil,
             .ultraWide where ultraWideIntrinsics != nil:
            return
        default:
            break
        }
        guard let data = CMGetAttachment(
            sampleBuffer,
            key: kCMSampleBufferAttachmentKey_CameraIntrinsicMatrix,
            attachmentModeOut: nil
        ) as? Data else { return }
        let matrix = data.withUnsafeBytes {
            $0.loadUnaligned(as: matrix_float3x3.self)
        }
        let intrinsics = FirstFrameIntrinsics(
            fx: matrix.columns.0.x,
            fy: matrix.columns.1.y,
            cx: matrix.columns.2.x,
            cy: matrix.columns.2.y,
            width: UInt32(CVPixelBufferGetWidth(imageBuffer)),
            height: UInt32(CVPixelBufferGetHeight(imageBuffer))
        )
        switch kind {
        case .wide: wideIntrinsics = intrinsics
        case .ultraWide: ultraWideIntrinsics = intrinsics
        }
        appLog.info(
            "multicam: first-frame intrinsics stream=\(kind.streamID) fx=\(intrinsics.fx) fy=\(intrinsics.fy) cx=\(intrinsics.cx) cy=\(intrinsics.cy) size=\(intrinsics.width)x\(intrinsics.height)"
        )
    }
}

extension MultiCamSource: CaptureSource {}

private actor FactoryCalibrationCache {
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
