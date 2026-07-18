import SensorProto
import simd

/// Wire-ready pose and intrinsics extracted from one ARKit camera frame.
/// Matrix interpretation is pinned by docs/arkit-conventions.md.
public struct ARKitFrameMetadata: Sendable, Equatable {
    public let world: IphoneRerun_V1_WorldPose
    public let depth: ArkitDepthFrame?

    public init(
        transform: simd_float4x4,
        intrinsics: simd_float3x3,
        width: UInt32,
        height: UInt32,
        depth: ArkitDepthFrame? = nil
    ) {
        let rotation = simd_quatf(transform).vector

        var world = IphoneRerun_V1_WorldPose()
        world.translationX = Double(transform.columns.3.x)
        world.translationY = Double(transform.columns.3.y)
        world.translationZ = Double(transform.columns.3.z)
        world.quaternionX = Double(rotation.x)
        world.quaternionY = Double(rotation.y)
        world.quaternionZ = Double(rotation.z)
        world.quaternionW = Double(rotation.w)

        var cameraIntrinsics = IphoneRerun_V1_CameraIntrinsics()
        cameraIntrinsics.fx = Double(intrinsics.columns.0.x)
        cameraIntrinsics.fy = Double(intrinsics.columns.1.y)
        cameraIntrinsics.cx = Double(intrinsics.columns.2.x)
        cameraIntrinsics.cy = Double(intrinsics.columns.2.y)
        cameraIntrinsics.width = width
        cameraIntrinsics.height = height
        world.intrinsics = cameraIntrinsics
        self.world = world
        self.depth = depth
    }
}
