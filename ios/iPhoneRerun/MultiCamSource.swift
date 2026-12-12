import AVFoundation
import Foundation
import StreamCore
import Synchronization
import simd

final class MultiCamSource: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureDepthDataOutputDelegate, @unchecked Sendable {
    private struct Callbacks: ~Copyable {
        var onVideo: (@Sendable (String, Int64, Bool, Data) -> Void)?
        var onDepth: (@Sendable (Int64, PackedDepthBuffer) -> Void)?
        var onCalibration: (@Sendable () -> Void)?
        var onCounters: (@Sendable (Int) -> Void)?
        var onError: (@Sendable (String) -> Void)?
    }
    private enum Cam: String { case wide, ultrawide }
    private static let factoryCalibration = FactoryCalibrationCache()

    private let queue = DispatchQueue(label: "com.emve.iphonererun.multicam"), callbacks = Mutex(Callbacks())
    private var session: AVCaptureMultiCamSession?, observers: [NSObjectProtocol] = []
    private var outputKinds: [ObjectIdentifier: Cam] = [:], encoders: [Cam: H264Encoder] = [:]
    private var intrinsics: [Cam: CameraIntrinsics] = [:], depthIntrinsics: CameraIntrinsics?
    private var ultraWideExtrinsic: [Float]?, captured = 0, encoded = 0, generation: UInt64 = 0

    func setCallbacks(
        video: (@Sendable (String, Int64, Bool, Data) -> Void)?, depth: (@Sendable (Int64, PackedDepthBuffer) -> Void)?,
        calibration: (@Sendable () -> Void)?, counters: (@Sendable (Int) -> Void)?, error: (@Sendable (String) -> Void)?
    ) {
        callbacks.withLock { $0.onVideo = video; $0.onDepth = depth; $0.onCalibration = calibration; $0.onCounters = counters; $0.onError = error }
    }

    static var supportsDepth: Bool {
        guard let uw = AVCaptureDevice.default(.builtInUltraWideCamera, for: .video, position: .back),
              let lidar = AVCaptureDevice.default(.builtInLiDARDepthCamera, for: .video, position: .back) else { return false }
        return lidarVideoFormat(for: lidar, ultraWide: uw) != nil
    }

    func start() async throws {
        guard AVCaptureMultiCamSession.isMultiCamSupported else {
            let e = err("dual-camera capture requires AVCaptureMultiCamSession support")
            callbacks.withLock { $0.onError }?(e.localizedDescription); throw e
        }
        // Dual-wide virtual photo session cannot coexist with MultiCam; fetch once and stop it first.
        let ext = await Self.factoryCalibration.value()
        try await withCheckedThrowingContinuation { cont in
            queue.async {
                do { try self.startLocked(extrinsic: ext); cont.resume() }
                catch {
                    appLog.error("multicam: start failed: \(error.localizedDescription)")
                    self.callbacks.withLock { $0.onError }?(error.localizedDescription)
                    self.stopLocked(); cont.resume(throwing: error)
                }
            }
        }
    }

    func stop() async { await withCheckedContinuation { c in queue.async { self.stopLocked(); c.resume() } } }
    func requestKeyframe() { queue.async { self.encoders.values.forEach { $0.requestKeyframe() } } }

    func calibrations() async -> [CameraCalibration] {
        for _ in 0..<50 {
            let snap: (CameraIntrinsics?, CameraIntrinsics?, CameraIntrinsics?, [Float]?) = await withCheckedContinuation { c in
                queue.async { c.resume(returning: (self.intrinsics[.wide], self.intrinsics[.ultrawide], self.depthIntrinsics, self.ultraWideExtrinsic)) }
            }
            if let w = snap.0, let uw = snap.1 {
                return [CameraCalibration(name: "wide", intrinsics: w), CameraCalibration(name: "ultrawide", intrinsics: uw, parentFromCamera: snap.3)]
                    + (snap.2.map { [CameraCalibration(name: "depth", intrinsics: $0)] } ?? [])
            }
            guard (try? await Task.sleep(for: .milliseconds(100))) != nil else { return [] }
        }
        appLog.error("multicam: calibration timed out waiting for first-frame intrinsics")
        return []
    }

    private func startLocked(extrinsic: [Float]?) throws {
        guard session == nil else { return }
        generation &+= 1; captured = 0; encoded = 0; intrinsics.removeAll(); depthIntrinsics = nil; ultraWideExtrinsic = extrinsic
        guard let uw = AVCaptureDevice.default(.builtInUltraWideCamera, for: .video, position: .back),
              let fallback = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back) else { throw err("missing rear cameras") }
        let lidar = AVCaptureDevice.default(.builtInLiDARDepthCamera, for: .video, position: .back)
        let lidarFmt = lidar.flatMap { Self.lidarVideoFormat(for: $0, ultraWide: uw) }
        let s = AVCaptureMultiCamSession()
        s.beginConfiguration()
        try addCamera(lidarFmt != nil ? lidar! : fallback, kind: .wide, to: s, format: lidarFmt, withDepth: lidarFmt != nil)
        try addCamera(uw, kind: .ultrawide, to: s, format: nil, withDepth: false)
        s.commitConfiguration()
        guard s.hardwareCost <= 1.0 else { throw err("dual-camera hardware cost \(s.hardwareCost) exceeds 1.0") }
        for (name, label) in [(AVCaptureSession.wasInterruptedNotification, "interrupted"), (AVCaptureSession.runtimeErrorNotification, "runtime error")] {
            observers.append(NotificationCenter.default.addObserver(forName: name, object: s, queue: nil) { [weak self, weak s] n in
                let detail = String(describing: n.userInfo?[AVCaptureSessionInterruptionReasonKey] ?? n.userInfo?[AVCaptureSessionErrorKey] ?? "unknown")
                guard let self else { return }
                self.queue.async { if s === self.session { self.failLocked("session \(label): \(detail)") } }
            })
        }
        session = s; s.startRunning()
        appLog.info("multicam: started 1280x720@30 lidar=\(lidarFmt != nil) cost=\(s.hardwareCost)")
    }

    private func attach(_ out: AVCaptureOutput, port: AVCaptureInput.Port, to s: AVCaptureMultiCamSession, label: String) throws -> AVCaptureConnection {
        guard s.canAddOutput(out) else { throw err("cannot add \(label) output") }
        s.addOutputWithNoConnections(out)
        let conn = AVCaptureConnection(inputPorts: [port], output: out)
        guard s.canAddConnection(conn) else { throw err("cannot add \(label) connection") }
        s.addConnection(conn)
        return conn
    }

    private func addCamera(_ dev: AVCaptureDevice, kind: Cam, to s: AVCaptureMultiCamSession, format: AVCaptureDevice.Format?, withDepth: Bool) throws {
        let fmt = format ?? dev.formats.first { f in
            let d = CMVideoFormatDescriptionGetDimensions(f.formatDescription)
            return f.isMultiCamSupported && d.width == 1280 && d.height == 720 && f.videoSupportedFrameRateRanges.contains { $0.minFrameRate <= 30 && 30 <= $0.maxFrameRate }
        }
        guard let fmt else { throw err("no 1280x720@30 MultiCam format for \(kind.rawValue)") }
        try dev.lockForConfiguration()
        dev.activeFormat = fmt
        dev.activeVideoMinFrameDuration = CMTime(value: 1, timescale: 30)
        dev.activeVideoMaxFrameDuration = CMTime(value: 1, timescale: 30)
        dev.unlockForConfiguration()
        let input = try AVCaptureDeviceInput(device: dev)
        guard s.canAddInput(input), let port = input.ports(for: .video, sourceDeviceType: dev.deviceType, sourceDevicePosition: .back).first else {
            throw err("cannot add \(kind.rawValue)")
        }
        s.addInputWithNoConnections(input)
        let out = AVCaptureVideoDataOutput()
        out.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange]
        out.alwaysDiscardsLateVideoFrames = true; out.setSampleBufferDelegate(self, queue: queue)
        let conn = try attach(out, port: port, to: s, label: kind.rawValue)
        if conn.isVideoStabilizationSupported { conn.preferredVideoStabilizationMode = .off }
        if conn.isCameraIntrinsicMatrixDeliverySupported { conn.isCameraIntrinsicMatrixDeliveryEnabled = true }
        outputKinds[ObjectIdentifier(out)] = kind
        if withDepth {
            let depthFmts = fmt.supportedDepthDataFormats.filter { CMFormatDescriptionGetMediaSubType($0.formatDescription) == kCVPixelFormatType_DepthFloat16 }
            let counts = depthFmts.map { let d = CMVideoFormatDescriptionGetDimensions($0.formatDescription); return Int(d.width * d.height) }
            guard let idx = DualCameraDepthPolicy.largestDepthFormatIndex(pixelCounts: counts),
                  let dport = input.ports.first(where: { $0.mediaType == .depthData }) else { throw err("no LiDAR depth port") }
            try dev.lockForConfiguration(); dev.activeDepthDataFormat = depthFmts[idx]; dev.unlockForConfiguration()
            let dout = AVCaptureDepthDataOutput(); dout.isFilteringEnabled = false; dout.alwaysDiscardsLateDepthData = true
            dout.setDelegate(self, callbackQueue: queue)
            _ = try attach(dout, port: dport, to: s, label: "depth")
        }
    }

    private static func lidarVideoFormat(for lidar: AVCaptureDevice, ultraWide: AVCaptureDevice) -> AVCaptureDevice.Format? {
        let disc = AVCaptureDevice.DiscoverySession(deviceTypes: [.builtInLiDARDepthCamera, .builtInUltraWideCamera], mediaType: .video, position: .back)
        guard disc.supportedMultiCamDeviceSets.contains(where: { $0.contains(lidar) && $0.contains(ultraWide) }) else { return nil }
        return lidar.formats.first { f in
            let d = CMVideoFormatDescriptionGetDimensions(f.formatDescription)
            let counts = f.supportedDepthDataFormats.compactMap { df -> Int? in
                guard CMFormatDescriptionGetMediaSubType(df.formatDescription) == kCVPixelFormatType_DepthFloat16 else { return nil }
                let s = CMVideoFormatDescriptionGetDimensions(df.formatDescription); return Int(s.width * s.height)
            }
            return DualCameraDepthPolicy.eligible(DualCameraDepthCandidate(
                isLidar: true, pairedWithUltraWide: true, width: Int(d.width), height: Int(d.height),
                supports30FPS: f.videoSupportedFrameRateRanges.contains { $0.minFrameRate <= 30 && 30 <= $0.maxFrameRate },
                isMultiCamSupported: f.isMultiCamSupported, depthFloat16PixelCounts: counts))
        }
    }

    private func stopLocked() {
        generation &+= 1
        observers.forEach { NotificationCenter.default.removeObserver($0) }; observers.removeAll()
        encoders.values.forEach { $0.invalidate() }; encoders.removeAll()
        session?.stopRunning(); session = nil; outputKinds.removeAll()
        appLog.info("multicam: stopped (captured=\(captured) encoded=\(encoded))")
    }

    private func failLocked(_ msg: String) { appLog.error("multicam: \(msg)"); stopLocked(); callbacks.withLock { $0.onError }?(msg) }
    private func err(_ msg: String) -> NSError { NSError(domain: "MultiCamSource", code: 1, userInfo: [NSLocalizedDescriptionKey: msg]) }

    func captureOutput(_ output: AVCaptureOutput, didOutput sb: CMSampleBuffer, from conn: AVCaptureConnection) {
        guard let kind = outputKinds[ObjectIdentifier(output)], let pb = CMSampleBufferGetImageBuffer(sb) else { return }
        if intrinsics[kind] == nil, let d = CMGetAttachment(sb, key: kCMSampleBufferAttachmentKey_CameraIntrinsicMatrix, attachmentModeOut: nil) as? Data {
            intrinsics[kind] = CameraIntrinsics(matrix: d.withUnsafeBytes { $0.loadUnaligned(as: matrix_float3x3.self) },
                                                width: UInt32(CVPixelBufferGetWidth(pb)), height: UInt32(CVPixelBufferGetHeight(pb)))
        }
        do {
            let enc = try encoders[kind] ?? { let e = try H264Encoder(for: pb, generation: generation, callbackQueue: queue); encoders[kind] = e; return e }()
            captured += 1
            enc.encode(imageBuffer: pb, pts: CMSampleBufferGetPresentationTimeStamp(sb)) { [weak self] gen, ptsNs, kf, data in
                guard let self, gen == self.generation else { return }
                self.encoded += 1; self.callbacks.withLock { $0.onVideo }?(kind.rawValue, ptsNs, kf, data)
            }
            if captured % 150 == 0 { callbacks.withLock { $0.onCounters }?(captured) }
        } catch { failLocked("\(kind.rawValue) encoder failed: \(error)") }
    }

    func depthDataOutput(_ output: AVCaptureDepthDataOutput, didOutput depthData: AVDepthData, timestamp: CMTime, connection: AVCaptureConnection) {
        if depthIntrinsics == nil, let cal = depthData.cameraCalibrationData {
            let d = cal.intrinsicMatrixReferenceDimensions
            depthIntrinsics = CameraIntrinsics(matrix: cal.intrinsicMatrix, width: UInt32(d.width), height: UInt32(d.height))
            callbacks.withLock { $0.onCalibration }?()
        }
        let map = depthData.depthDataMap
        CVPixelBufferLockBaseAddress(map, .readOnly); defer { CVPixelBufferUnlockBaseAddress(map, .readOnly) }
        guard CVPixelBufferGetPixelFormatType(map) == kCVPixelFormatType_DepthFloat16, let base = CVPixelBufferGetBaseAddress(map) else { return }
        let w = CVPixelBufferGetWidth(map), h = CVPixelBufferGetHeight(map), stride = CVPixelBufferGetBytesPerRow(map) / MemoryLayout<Float16>.size
        let packed = DepthConversion.uint16MillimetersLE(values: UnsafeBufferPointer(start: base.assumingMemoryBound(to: Float16.self), count: stride * h), width: w, height: h, sourceRowStride: stride)
        callbacks.withLock { $0.onDepth }?(Int64(CMTimeGetSeconds(timestamp) * 1e9), packed)
    }
}

private actor FactoryCalibrationCache {
    private var cached: [Float]??
    func value() async -> [Float]? {
        if let cached { return cached }
        let (result, permanent) = await FactoryCalibrationFetcher().fetch()
        if permanent { cached = result }
        return result
    }
}

private final class FactoryCalibrationFetcher: NSObject, AVCapturePhotoCaptureDelegate, @unchecked Sendable {
    private struct State: ~Copyable { var cont: CheckedContinuation<([Float]?, Bool), Never>?; var expected = 0, received = 0; var extrinsic: [Float]? }
    private let queue = DispatchQueue(label: "com.emve.iphonererun.factory-calibration"), state = Mutex(State())
    private var session: AVCaptureSession?

    func fetch() async -> ([Float]?, Bool) {
        await withCheckedContinuation { cont in state.withLock { $0.cont = cont }; queue.async { self.startLocked() } }
    }

    private func startLocked() {
        do {
            guard let dev = AVCaptureDevice.default(.builtInDualWideCamera, for: .video, position: .back) else { finish(nil, permanent: true); return }
            let s = AVCaptureSession(), out = AVCapturePhotoOutput()
            if dev.isGeometricDistortionCorrectionSupported { try dev.lockForConfiguration(); dev.isGeometricDistortionCorrectionEnabled = false; dev.unlockForConfiguration() }
            out.isContentAwareDistortionCorrectionEnabled = false
            let input = try AVCaptureDeviceInput(device: dev)
            s.beginConfiguration(); s.sessionPreset = .photo
            guard s.canAddInput(input), s.canAddOutput(out) else { appLog.error("multicam: factory calibration add failed"); finish(nil, permanent: false); return }
            s.addInput(input); s.addOutput(out); s.commitConfiguration()
            if out.isVirtualDeviceConstituentPhotoDeliverySupported { out.isVirtualDeviceConstituentPhotoDeliveryEnabled = true }
            session = s; s.startRunning()
            if out.isVirtualDeviceConstituentPhotoDeliverySupported, !out.isVirtualDeviceConstituentPhotoDeliveryEnabled {
                out.isVirtualDeviceConstituentPhotoDeliveryEnabled = true
            }
            guard out.isVirtualDeviceConstituentPhotoDeliverySupported, out.isVirtualDeviceConstituentPhotoDeliveryEnabled, out.isCameraCalibrationDataDeliverySupported else {
                appLog.error("multicam: factory calibration unsupported"); finish(nil, permanent: true); return
            }
            state.withLock { $0.expected = dev.constituentDevices.count }
            let cfg = AVCapturePhotoSettings()
            cfg.virtualDeviceConstituentPhotoDeliveryEnabledDevices = dev.constituentDevices
            cfg.isCameraCalibrationDataDeliveryEnabled = true
            out.capturePhoto(with: cfg, delegate: self)
            queue.asyncAfter(deadline: .now() + 10) {
                appLog.error("multicam: factory calibration timed out")
                let ext = self.state.withLock { $0.extrinsic }
                self.finish(ext, permanent: ext != nil)
            }
        } catch { appLog.error("multicam: factory calibration failed: \(error)"); finish(nil, permanent: false) }
    }

    func photoOutput(_ output: AVCapturePhotoOutput, didFinishProcessingPhoto photo: AVCapturePhoto, error: Error?) {
        if let error { appLog.error("multicam: factory calibration photo error: \(error)") }
        let ext: [Float]? = photo.sourceDeviceType == .builtInUltraWideCamera ? photo.cameraCalibrationData.map {
            let m = $0.extrinsicMatrix
            return [m.columns.0.x, m.columns.0.y, m.columns.0.z, 0, m.columns.1.x, m.columns.1.y, m.columns.1.z, 0,
                    m.columns.2.x, m.columns.2.y, m.columns.2.z, 0, m.columns.3.x / 1000, m.columns.3.y / 1000, m.columns.3.z / 1000, 1]
        } : nil
        let done: ([Float]?, Bool) = state.withLock { s in s.received += 1; if let ext { s.extrinsic = ext }; return (s.extrinsic, s.received >= s.expected) }
        if done.1 { finish(done.0, permanent: true) }
    }

    private func finish(_ ext: [Float]?, permanent: Bool) {
        guard let cont = state.withLock({ let c = $0.cont; $0.cont = nil; return c }) else { return }
        queue.async { self.session?.stopRunning(); self.session = nil; cont.resume(returning: (ext, permanent)) }
    }
}
