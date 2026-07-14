import SensorProto
import simd

/// Wire-ready pose and intrinsics extracted from one ARKit camera frame.
/// Matrix interpretation is pinned by docs/arkit-conventions.md.
public struct ARKitFrameMetadata: Sendable, Equatable {
    public let pose: IphoneRerun_V1_CameraPose
    public let intrinsics: IphoneRerun_V1_CameraIntrinsics
    public let depth: ArkitDepthFrame?

    public init(
        transform: simd_float4x4,
        intrinsics: simd_float3x3,
        width: UInt32,
        height: UInt32,
        depth: ArkitDepthFrame? = nil
    ) {
        let rotation = simd_quatf(transform).vector

        var pose = IphoneRerun_V1_CameraPose()
        pose.translationX = Double(transform.columns.3.x)
        pose.translationY = Double(transform.columns.3.y)
        pose.translationZ = Double(transform.columns.3.z)
        pose.quaternionX = Double(rotation.x)
        pose.quaternionY = Double(rotation.y)
        pose.quaternionZ = Double(rotation.z)
        pose.quaternionW = Double(rotation.w)
        self.pose = pose

        var cameraIntrinsics = IphoneRerun_V1_CameraIntrinsics()
        cameraIntrinsics.fx = Double(intrinsics.columns.0.x)
        cameraIntrinsics.fy = Double(intrinsics.columns.1.y)
        cameraIntrinsics.cx = Double(intrinsics.columns.2.x)
        cameraIntrinsics.cy = Double(intrinsics.columns.2.y)
        cameraIntrinsics.width = width
        cameraIntrinsics.height = height
        self.intrinsics = cameraIntrinsics
        self.depth = depth
    }
}
