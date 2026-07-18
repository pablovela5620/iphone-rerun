import ARKit
import Foundation
import SensorProto
import StreamCore
import Synchronization

enum ARKitSourceError: Error {
    case unsupported
}

extension ARKitSource: CaptureSource {
    var cameraName: String { "arkit-rgb" }
    var videoStreamIDs: [String] { [Self.videoStreamID] }
    var depthStreamID: String { NodeRuntimeStream.depth }
    var includeAttitude: Bool { false }

    func capabilities(imu: ImuCapabilities) -> NodeCapabilities {
        NodeCapabilities.captureMode(
            camera: cameraName,
            videoStreamIDs: videoStreamIDs,
            supportsImu: imu.available,
            supportsMotionAttitude: imu.available && imu.attitudeAvailable,
            supportsArkitDepth: ARWorldTrackingConfiguration.supportsFrameSemantics(.sceneDepth),
            supportsLidarDepth: false
        )
    }

    func calibrations() async -> [IphoneRerun_V1_CameraCalibration] { [] }

    func configureRuntimeCallbacks(
        submissions: CaptureRuntimeSubmissions,
        onEncoded: @escaping @Sendable () -> Void,
        onCounters: @escaping @Sendable (Int) -> Void,
        onError: @escaping @Sendable (String) -> Void
    ) {
        onEncodedSample = { ptsNs, keyframe, config, data, metadata in
            submissions.arkitFrame(ptsNs, keyframe, config, data, metadata)
            onEncoded()
        }
        self.onCounters = onCounters
        self.onError = onError
    }

    func clearRuntimeCallbacks() {
        onEncodedSample = nil
        onCounters = nil
        onError = nil
    }

    func setPreviewTargets(
        camera: @escaping @Sendable (CMSampleBuffer) -> Void,
        depth: @escaping @Sendable (CMSampleBuffer) -> Void
    ) {
        onPreviewFrame = camera
        onDepthPreviewFrame = depth
    }

    func clearPreviewTargets() {
        onPreviewFrame = nil
        onDepthPreviewFrame = nil
    }

    func samplesEncoded(from snapshot: NodeRuntimeSnapshot, currentValue: Int) -> Int {
        currentValue
    }
}

/// Gravity-aligned world tracking whose encoded access units retain metadata
/// from the exact ARFrame through the VideoToolbox completion callback.
final class ARKitSource: NSObject, ARSessionDelegate, @unchecked Sendable {
    typealias PreviewFrameCallback = @Sendable (CMSampleBuffer) -> Void
    typealias EncodedSampleCallback = @Sendable (
        _ ptsNs: Int64, _ keyframe: Bool, _ codecConfigID: UInt32,
        _ data: Data, _ metadata: ARKitFrameMetadata
    ) -> Void
    private struct Callbacks: ~Copyable {
        var encodedSample: EncodedSampleCallback?
        var previewFrame: PreviewFrameCallback?
        var depthPreviewFrame: PreviewFrameCallback?
        var counters: (@Sendable (Int) -> Void)?
        var error: (@Sendable (String) -> Void)?
    }

    private let queue = DispatchQueue(label: "com.emve.iphonererun.arkit")
    private let callbacks = Mutex(Callbacks())
    private let codecConfigIDs: CodecConfigIDAllocator
    private var session: ARSession?
    private var encoder: H264Encoder?
    private var capturedCount = 0
    private var encodedCount = 0
    private var generation: UInt64 = 0
    private var depthEnabled = false
    private let previewHandoff = LatestFrameHandoff<CVPixelBuffer>.cameraPreview(
        labelSuffix: "arkit",
        onError: { appLog.error("arkit: preview sample creation failed: \($0)") }
    )
    private let depthPreviewHandoff = LatestFrameHandoff<PackedDepthBuffer>.depthPreview(
        labelSuffix: "arkit",
        onError: { appLog.error("arkit: depth preview sample creation failed: \($0)") }
    )

    init(codecConfigIDs: CodecConfigIDAllocator) {
        self.codecConfigIDs = codecConfigIDs
    }

    var onEncodedSample: EncodedSampleCallback? {
        get { callbacks.withLock { $0.encodedSample } }
        set { callbacks.withLock { $0.encodedSample = newValue } }
    }
    var onPreviewFrame: PreviewFrameCallback? {
        get { callbacks.withLock { $0.previewFrame } }
        set { callbacks.withLock { $0.previewFrame = newValue } }
    }
    var onDepthPreviewFrame: PreviewFrameCallback? {
        get { callbacks.withLock { $0.depthPreviewFrame } }
        set { callbacks.withLock { $0.depthPreviewFrame = newValue } }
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
        try await withCheckedThrowingContinuation { continuation in
            queue.async {
                do {
                    try self.startLocked()
                    continuation.resume()
                } catch {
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

    func setDepthEnabled(_ enabled: Bool) async {
        await withCheckedContinuation { continuation in
            queue.async {
                guard self.depthEnabled != enabled else {
                    continuation.resume()
                    return
                }
                self.depthEnabled = enabled
                guard let session = self.session else {
                    continuation.resume()
                    return
                }
                self.generation &+= 1
                self.encoder?.invalidate()
                self.encoder = nil
                session.run(self.makeConfiguration())
                continuation.resume()
            }
        }
    }

    private func startLocked() throws {
        guard session == nil else { return }
        encoder?.invalidate()
        encoder = nil
        guard ARWorldTrackingConfiguration.isSupported else {
            let message = "ARKit world tracking unsupported on this device"
            callbacks.withLock { $0.error }?(message)
            throw ARKitSourceError.unsupported
        }
        generation &+= 1
        let configuration = makeConfiguration()
        let session = ARSession()
        session.delegateQueue = queue
        session.delegate = self
        self.session = session
        capturedCount = 0
        encodedCount = 0
        session.run(configuration)
        let resolution = configuration.videoFormat.imageResolution
        appLog.info(
            "arkit: started \(Int(resolution.width))x\(Int(resolution.height))@\(configuration.videoFormat.framesPerSecond) device=\(configuration.videoFormat.captureDeviceType.rawValue)"
        )
        for format in ARWorldTrackingConfiguration.supportedVideoFormats {
            let size = format.imageResolution
            appLog.info(
                "arkit: format \(Int(size.width))x\(Int(size.height))@\(format.framesPerSecond) device=\(format.captureDeviceType.rawValue)"
            )
        }
    }

    private func makeConfiguration() -> ARWorldTrackingConfiguration {
        let configuration = ARWorldTrackingConfiguration()
        configuration.worldAlignment = .gravity
        if let format = Self.selectedVideoFormat() {
            configuration.videoFormat = format
        }
        if depthEnabled,
           ARWorldTrackingConfiguration.supportsFrameSemantics(.sceneDepth) {
            configuration.frameSemantics.insert(.sceneDepth)
        }
        return configuration
    }

    private func stopLocked() {
        generation &+= 1
        session?.pause()
        session?.delegate = nil
        session = nil
        encoder?.invalidate()
        encoder = nil
        appLog.info("arkit: stopped (captured=\(capturedCount) encoded=\(encodedCount))")
    }

    func requestKeyframe() { queue.async { self.encoder?.requestKeyframe() } }

    /// The 30 fps format this source will run: ultra-wide when ARKit offers
    /// one (no current iPhone does — every world-tracking format on e.g. the
    /// iPhone 12 mini is the wide camera), then smallest resolution.
    static func selectedVideoFormat() -> ARConfiguration.VideoFormat? {
        let thirtyFPS = ARWorldTrackingConfiguration.supportedVideoFormats
            .filter { $0.framesPerSecond == 30 }
        let ultraWide = thirtyFPS.filter {
            $0.captureDeviceType == .builtInUltraWideCamera
        }
        return (ultraWide.isEmpty ? thirtyFPS : ultraWide).min {
            $0.imageResolution.width * $0.imageResolution.height
                < $1.imageResolution.width * $1.imageResolution.height
        }
    }

    /// Logical stream id naming the camera ARKit will actually capture from.
    static var videoStreamID: String {
        switch selectedVideoFormat()?.captureDeviceType {
        case .builtInUltraWideCamera: "video/ultrawide"
        case .builtInTelephotoCamera: "video/telephoto"
        default: "video/wide"
        }
    }

    func session(_ session: ARSession, didUpdate frame: ARFrame) {
        guard session === self.session else { return }
        let pixelBuffer = frame.capturedImage
        let presentationTimeStamp = CMTime(
            seconds: frame.timestamp,
            preferredTimescale: 1_000_000_000
        )
        if encoder == nil {
            do {
                let codecConfigID = codecConfigIDs.allocate()
                encoder = try H264Encoder.forImageBuffer(
                    pixelBuffer,
                    generation: generation,
                    codecConfigID: codecConfigID,
                    callbackQueue: queue
                )
            } catch {
                failLocked("encoder creation failed: \(error)")
                return
            }
        }
        guard let encoder else { return }

        capturedCount += 1
        let camera = frame.camera
        let depth = depthEnabled ? Self.extractDepth(from: frame.sceneDepth) : nil
        let metadata = ARKitFrameMetadata(
            transform: camera.transform,
            intrinsics: camera.intrinsics,
            width: UInt32(camera.imageResolution.width),
            height: UInt32(camera.imageResolution.height),
            depth: depth
        )
        encoder.encode(
            imageBuffer: pixelBuffer,
            presentationTimeStamp: presentationTimeStamp
        ) { [weak self] generation, ptsNs, keyframe, codecConfigID, data in
            guard let self, generation == self.generation else { return }
            self.encodedCount += 1
            self.callbacks.withLock { $0.encodedSample }?(
                ptsNs,
                keyframe,
                codecConfigID,
                data,
                metadata
            )
            if let depth = metadata.depth,
               let preview = self.callbacks.withLock({ $0.depthPreviewFrame }) {
                self.depthPreviewHandoff.submit(
                    PackedDepthBuffer(
                        width: Int(depth.width),
                        height: Int(depth.height),
                        rowStrideBytes: Int(depth.width) * 2,
                        data: depth.depthMillimetersLE
                    ),
                    presentationTimeStamp: presentationTimeStamp,
                    target: preview
                )
            }
        }
        if let preview = callbacks.withLock({ $0.previewFrame }) {
            previewHandoff.submit(
                pixelBuffer,
                presentationTimeStamp: presentationTimeStamp,
                target: preview
            )
        }
        if capturedCount % 150 == 0 {
            callbacks.withLock { $0.counters }?(capturedCount)
        }
    }

    private static func extractDepth(from sceneDepth: ARDepthData?) -> ArkitDepthFrame? {
        guard let sceneDepth else { return nil }
        let depthMap = sceneDepth.depthMap
        CVPixelBufferLockBaseAddress(depthMap, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(depthMap, .readOnly) }
        guard CVPixelBufferGetPixelFormatType(depthMap) == kCVPixelFormatType_DepthFloat32,
              let base = CVPixelBufferGetBaseAddress(depthMap) else { return nil }
        let width = CVPixelBufferGetWidth(depthMap)
        let height = CVPixelBufferGetHeight(depthMap)
        let sourceStride = CVPixelBufferGetBytesPerRow(depthMap) / MemoryLayout<Float>.size
        let floats = base.assumingMemoryBound(to: Float.self)
        let values = UnsafeBufferPointer(start: floats, count: sourceStride * height)
        let converted = DepthConversion.uint16MillimetersLE(
            values: values,
            width: width,
            height: height,
            sourceRowStride: sourceStride
        )
        let confidence = sceneDepth.confidenceMap.flatMap { map -> Data? in
            CVPixelBufferLockBaseAddress(map, .readOnly)
            defer { CVPixelBufferUnlockBaseAddress(map, .readOnly) }
            guard CVPixelBufferGetWidth(map) == width,
                  CVPixelBufferGetHeight(map) == height,
                  let base = CVPixelBufferGetBaseAddress(map) else { return nil }
            let rowStride = CVPixelBufferGetBytesPerRow(map)
            let bytes = base.assumingMemoryBound(to: UInt8.self)
            var packed = Data(capacity: width * height)
            for row in 0..<height {
                packed.append(bytes.advanced(by: row * rowStride), count: width)
            }
            return packed
        }
        return ArkitDepthFrame(
            width: UInt32(width),
            height: UInt32(height),
            depthMillimetersLE: converted.data,
            confidence: confidence
        )
    }

    func session(_ session: ARSession, didFailWithError error: Error) {
        guard session === self.session else { return }
        failLocked("session failed: \(error)")
    }

    func sessionWasInterrupted(_ session: ARSession) {
        guard session === self.session else { return }
        appLog.info("arkit: session interrupted")
    }

    func sessionInterruptionEnded(_ session: ARSession) {
        guard session === self.session else { return }
        // ARKit resumes its existing configuration and coordinate frame. If
        // that recovery fails, didFailWithError drives the full source retry.
        appLog.info("arkit: session interruption ended; awaiting resumed frames")
    }

    private func failLocked(_ message: String) {
        appLog.error("arkit: \(message)")
        stopLocked()
        callbacks.withLock { $0.error }?(message)
    }
}
