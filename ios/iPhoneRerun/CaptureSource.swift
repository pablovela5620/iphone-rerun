import AVFoundation
import SensorProto
import StreamCore

protocol CaptureSource: AnyObject, Sendable {
    var cameraName: String { get }
    var videoStreamIDs: [String] { get }
    var depthStreamID: String { get }
    var includeAttitude: Bool { get }

    func capabilities(imu: ImuCapabilities) -> NodeCapabilities
    func start() async throws
    func stop() async
    func requestKeyframe()
    func setDepthEnabled(_ enabled: Bool) async
    func calibrations() async -> [IphoneRerun_V1_CameraCalibration]
    func configureRuntimeCallbacks(
        submissions: CaptureRuntimeSubmissions,
        onEncoded: @escaping @Sendable () -> Void,
        onCounters: @escaping @Sendable (Int) -> Void,
        onError: @escaping @Sendable (String) -> Void
    )
    func clearRuntimeCallbacks()
    func setPreviewTargets(
        camera: @escaping @Sendable (CMSampleBuffer) -> Void,
        depth: @escaping @Sendable (CMSampleBuffer) -> Void
    )
    func clearPreviewTargets()
    func samplesEncoded(from snapshot: NodeRuntimeSnapshot, currentValue: Int) -> Int
}

struct ImuCapabilities: Sendable {
    let available: Bool
    let attitudeAvailable: Bool
}

struct CaptureRuntimeSubmissions: Sendable {
    let arkitFrame: ARKitSource.EncodedSampleCallback
    let video: MultiCamSource.EncodedSampleCallback
    let depth: MultiCamSource.DepthSampleCallback
    let reportCalibration: @Sendable () -> Void

    init(runtime: NetworkNodeRuntime) {
        arkitFrame = { [weak runtime] ptsNs, keyframe, config, data, metadata in
            runtime?.submitArkitFrame(
                sourceTimestampNs: ptsNs,
                keyframe: keyframe,
                codecConfigId: config,
                payload: data,
                pose: metadata.pose,
                intrinsics: metadata.intrinsics,
                depth: metadata.depth
            )
        }
        video = { [weak runtime] streamID, ptsNs, keyframe, config, data in
            runtime?.submitVideoSample(
                streamID: streamID,
                sourceTimestampNs: ptsNs,
                keyframe: keyframe,
                codecConfigId: config,
                payload: data
            )
        }
        depth = { [weak runtime] ptsNs, depth in
            runtime?.submitDepthSample(sourceTimestampNs: ptsNs, packed: depth)
        }
        reportCalibration = { [weak runtime] in
            Task { await runtime?.reportCalibration() }
        }
    }
}
