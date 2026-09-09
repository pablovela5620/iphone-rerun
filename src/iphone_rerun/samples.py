"""Domain events accepted by coordinator consumers."""

from dataclasses import dataclass, field
from typing import TypeAlias

from iphone_rerun.streams import CameraMode
from iphone_rerun.v1 import calibration_pb2, common_pb2, depth_pb2, imu_pb2, pose_pb2, video_pb2


@dataclass(slots=True, frozen=True)
class CalibrationEvent:
    """One epoch-scoped camera calibration from live control or MCAP."""

    node_id: str
    """Stable identifier of the sending sensor node, when known."""
    session_id: str
    """Coordinator session associated with the calibration, when known."""
    stream_epoch: int
    """Capture epoch for which the calibration is valid, when known."""
    stream_id: str
    """Video stream described by this calibration."""
    intrinsics_fx_fy_cx_cy: tuple[float, float, float, float]
    """Focal lengths and top-left-origin principal point, in pixels."""
    resolution_wh: tuple[int, int]
    """Streamed resolution as width and height."""
    parent_stream_id: str
    """Reference video stream, or empty for the rig root."""
    parent_from_camera: tuple[float, ...]
    """Column-major 4x4 camera-to-parent transform, or empty when absent."""
    calibration_id: int
    """Node-owned calibration revision within the session."""

    @classmethod
    def from_camera_proto(
        cls,
        camera: calibration_pb2.CameraCalibration,
        *,
        node_id: str = "",
        session_id: str = "",
        stream_epoch: int = 0,
    ) -> "CalibrationEvent":
        """Build a domain calibration from one camera protobuf."""
        return cls(
            node_id=node_id,
            session_id=session_id,
            stream_epoch=stream_epoch,
            stream_id=camera.stream_id,
            intrinsics_fx_fy_cx_cy=(
                camera.intrinsics.fx,
                camera.intrinsics.fy,
                camera.intrinsics.cx,
                camera.intrinsics.cy,
            ),
            resolution_wh=(camera.intrinsics.width, camera.intrinsics.height),
            parent_stream_id=camera.parent_stream_id,
            parent_from_camera=(
                tuple(camera.parent_from_camera.values)
                if camera.HasField("parent_from_camera")
                else ()
            ),
            calibration_id=camera.calibration_id,
        )


@dataclass(slots=True, frozen=True)
class SampleEventBase:
    """Identity and coordinator receive fields shared by accepted samples."""

    node_id: str
    """Stable identifier of the sending sensor node."""
    stream_id: str
    """Logical stream identifier within the node."""
    session_id: str
    """Coordinator process session stamped by the node."""
    stream_epoch: int
    """Continuous capture run containing this sample."""
    sequence: int
    """Per-epoch sequence number starting at one."""
    capture_id: int
    """Capture event identifier within the epoch."""
    source_timestamp_ns: int
    """Capture time in the node clock domain."""
    clock_domain_id: str
    """Identifier of the node clock domain."""
    receive_monotonic: float
    """Coordinator monotonic time when the sample was received."""
    admission_camera: CameraMode | str = field(default="", kw_only=True)
    """Camera mode captured atomically when the coordinator admitted the sample."""
    control_generation: int = field(default=0, kw_only=True)
    """Control connection generation that admitted the sample."""


@dataclass(slots=True, frozen=True)
class VideoSampleEvent(SampleEventBase):
    """One accepted H.264 video sample, independent of protobuf types."""

    keyframe: bool
    """Whether the H.264 access unit is independently decodable."""
    codec_config_id: int
    """Encoder configuration generation."""
    payload: bytes
    """One complete Annex-B H.264 access unit."""
    send_timestamp_ns: int
    """Node-clock timestamp when the sample was handed to gRPC."""

    @classmethod
    def from_proto(
        cls,
        sample: video_pb2.VideoSample,
        *,
        receive_monotonic: float = 0.0,
        admission_camera: CameraMode | str = "",
        control_generation: int = 0,
    ) -> "VideoSampleEvent":
        """Build one accepted video event from its wire sample."""
        identity: common_pb2.SampleIdentity = sample.identity
        return cls(
            node_id=identity.node_id,
            stream_id=identity.stream_id,
            session_id=identity.session_id,
            stream_epoch=identity.stream_epoch,
            sequence=identity.sequence,
            capture_id=identity.capture_id,
            source_timestamp_ns=identity.source_timestamp_ns,
            clock_domain_id=identity.clock_domain_id,
            receive_monotonic=receive_monotonic,
            admission_camera=admission_camera,
            control_generation=control_generation,
            keyframe=sample.keyframe,
            codec_config_id=sample.codec_config_id,
            payload=sample.payload,
            send_timestamp_ns=sample.send_timestamp_ns,
        )


@dataclass(slots=True, frozen=True)
class ArkitPoseEvent(SampleEventBase):
    """One accepted full ARKit camera pose with required camera geometry."""

    translation: tuple[float, float, float]
    """Measured ARKit camera position in meters."""
    quaternion_xyzw: tuple[float, float, float, float]
    """Camera-to-world rotation quaternion in xyzw order."""
    intrinsics_fx_fy_cx_cy: tuple[float, float, float, float]
    """ARKit focal lengths and principal point."""
    resolution_wh: tuple[int, int]
    """ARKit capture resolution."""

    @classmethod
    def from_proto(
        cls,
        sample: pose_pb2.PoseSample,
        *,
        receive_monotonic: float = 0.0,
        admission_camera: CameraMode | str = "",
        control_generation: int = 0,
    ) -> "ArkitPoseEvent":
        """Build one full ARKit pose from its validated wire sample."""
        if sample.WhichOneof("pose") != "world" or not sample.world.HasField("intrinsics"):
            raise ValueError("pose/arkit requires translation and camera intrinsics")
        identity: common_pb2.SampleIdentity = sample.identity
        world: pose_pb2.WorldPose = sample.world
        return cls(
            node_id=identity.node_id,
            stream_id=identity.stream_id,
            session_id=identity.session_id,
            stream_epoch=identity.stream_epoch,
            sequence=identity.sequence,
            capture_id=identity.capture_id,
            source_timestamp_ns=identity.source_timestamp_ns,
            clock_domain_id=identity.clock_domain_id,
            receive_monotonic=receive_monotonic,
            admission_camera=admission_camera,
            control_generation=control_generation,
            translation=(
                world.translation_x,
                world.translation_y,
                world.translation_z,
            ),
            quaternion_xyzw=(
                world.quaternion_x,
                world.quaternion_y,
                world.quaternion_z,
                world.quaternion_w,
            ),
            intrinsics_fx_fy_cx_cy=(
                world.intrinsics.fx,
                world.intrinsics.fy,
                world.intrinsics.cx,
                world.intrinsics.cy,
            ),
            resolution_wh=(world.intrinsics.width, world.intrinsics.height),
        )


@dataclass(slots=True, frozen=True)
class MotionAttitudeEvent(SampleEventBase):
    """One accepted orientation-only CoreMotion attitude sample."""

    quaternion_xyzw: tuple[float, float, float, float]
    """Device attitude quaternion in xyzw order."""

    @classmethod
    def from_proto(
        cls,
        sample: pose_pb2.PoseSample,
        *,
        receive_monotonic: float = 0.0,
        admission_camera: CameraMode | str = "",
        control_generation: int = 0,
    ) -> "MotionAttitudeEvent":
        """Build one orientation-only attitude from its validated wire sample."""
        if sample.WhichOneof("pose") != "attitude":
            raise ValueError("pose/motion requires device attitude")
        identity: common_pb2.SampleIdentity = sample.identity
        attitude: pose_pb2.DeviceAttitude = sample.attitude
        return cls(
            node_id=identity.node_id,
            stream_id=identity.stream_id,
            session_id=identity.session_id,
            stream_epoch=identity.stream_epoch,
            sequence=identity.sequence,
            capture_id=identity.capture_id,
            source_timestamp_ns=identity.source_timestamp_ns,
            clock_domain_id=identity.clock_domain_id,
            receive_monotonic=receive_monotonic,
            admission_camera=admission_camera,
            control_generation=control_generation,
            quaternion_xyzw=(
                attitude.quaternion_x,
                attitude.quaternion_y,
                attitude.quaternion_z,
                attitude.quaternion_w,
            ),
        )


PoseSampleEvent: TypeAlias = ArkitPoseEvent | MotionAttitudeEvent


def pose_event_from_proto(
    sample: pose_pb2.PoseSample,
    *,
    receive_monotonic: float = 0.0,
    admission_camera: CameraMode | str = "",
    control_generation: int = 0,
) -> PoseSampleEvent:
    """Build the pose variant selected by the wire oneof."""
    pose_variant: str | None = sample.WhichOneof("pose")
    if pose_variant == "world":
        event_type: type[ArkitPoseEvent] | type[MotionAttitudeEvent] = ArkitPoseEvent
    elif pose_variant == "attitude":
        event_type = MotionAttitudeEvent
    else:
        raise ValueError("pose sample must set world or attitude")
    return event_type.from_proto(
        sample,
        receive_monotonic=receive_monotonic,
        admission_camera=admission_camera,
        control_generation=control_generation,
    )


@dataclass(slots=True, frozen=True)
class ImuSampleEvent(SampleEventBase):
    """One accepted raw accelerometer and gyroscope sample."""

    acceleration_xyz: tuple[float, float, float]
    """Raw acceleration in g along the device x, y, and z axes."""
    angular_velocity_xyz: tuple[float, float, float]
    """Raw angular velocity in radians per second along x, y, and z."""

    @classmethod
    def from_proto(
        cls,
        sample: imu_pb2.ImuSample,
        *,
        receive_monotonic: float = 0.0,
        admission_camera: CameraMode | str = "",
        control_generation: int = 0,
    ) -> "ImuSampleEvent":
        """Build one accepted IMU event from its wire sample."""
        identity: common_pb2.SampleIdentity = sample.identity
        return cls(
            node_id=identity.node_id, stream_id=identity.stream_id,
            session_id=identity.session_id, stream_epoch=identity.stream_epoch,
            sequence=identity.sequence, capture_id=identity.capture_id,
            source_timestamp_ns=identity.source_timestamp_ns,
            clock_domain_id=identity.clock_domain_id,
            receive_monotonic=receive_monotonic,
            admission_camera=admission_camera, control_generation=control_generation,
            acceleration_xyz=(sample.accel_x, sample.accel_y, sample.accel_z),
            angular_velocity_xyz=(sample.gyro_x, sample.gyro_y, sample.gyro_z),
        )


@dataclass(slots=True, frozen=True)
class DepthSampleEvent(SampleEventBase):
    """One accepted UInt16 millimeter depth image, packed or PNG encoded."""

    width: int
    """Image width in pixels."""
    height: int
    """Image height in pixels."""
    row_stride_bytes: int
    """Bytes between consecutive image rows."""
    unit_scale: float
    """Meters represented by one integer depth unit."""
    invalid_value: int
    """Integer value representing invalid depth."""
    data: bytes
    """Packed little-endian UInt16 bytes or an encoded PNG, as specified by encoding."""

    encoding: int = depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE
    """Wire encoding: packed UInt16 or lossless 16-bit PNG."""

    @classmethod
    def from_proto(
        cls,
        sample: depth_pb2.DepthSample,
        *,
        receive_monotonic: float = 0.0,
        admission_camera: CameraMode | str = "",
        control_generation: int = 0,
    ) -> "DepthSampleEvent":
        """Build one accepted depth event from its wire sample."""
        identity: common_pb2.SampleIdentity = sample.identity
        return cls(
            node_id=identity.node_id, stream_id=identity.stream_id,
            session_id=identity.session_id, stream_epoch=identity.stream_epoch,
            sequence=identity.sequence, capture_id=identity.capture_id,
            source_timestamp_ns=identity.source_timestamp_ns,
            clock_domain_id=identity.clock_domain_id,
            receive_monotonic=receive_monotonic,
            admission_camera=admission_camera, control_generation=control_generation,
            width=sample.width, height=sample.height,
            row_stride_bytes=sample.row_stride_bytes, unit_scale=sample.unit_scale,
            invalid_value=sample.invalid_value, data=sample.data, encoding=sample.encoding,
        )


@dataclass(slots=True, frozen=True)
class ConfidenceSampleEvent(SampleEventBase):
    """One accepted uint8 ARKit confidence image."""

    width: int
    """Image width in pixels."""
    height: int
    """Image height in pixels."""
    row_stride_bytes: int
    """Bytes between consecutive image rows."""
    data: bytes
    """Row-major confidence values: zero low, one medium, two high."""

    @classmethod
    def from_proto(
        cls,
        sample: depth_pb2.ConfidenceSample,
        *,
        receive_monotonic: float = 0.0,
        admission_camera: CameraMode | str = "",
        control_generation: int = 0,
    ) -> "ConfidenceSampleEvent":
        """Build one accepted confidence event from its wire sample."""
        identity: common_pb2.SampleIdentity = sample.identity
        return cls(
            node_id=identity.node_id, stream_id=identity.stream_id,
            session_id=identity.session_id, stream_epoch=identity.stream_epoch,
            sequence=identity.sequence, capture_id=identity.capture_id,
            source_timestamp_ns=identity.source_timestamp_ns,
            clock_domain_id=identity.clock_domain_id,
            receive_monotonic=receive_monotonic,
            admission_camera=admission_camera, control_generation=control_generation,
            width=sample.width, height=sample.height,
            row_stride_bytes=sample.row_stride_bytes, data=sample.data,
        )


@dataclass(slots=True, frozen=True)
class AssociatedFrame:
    """One capture with whichever independently transported sides arrived."""

    video: VideoSampleEvent | None
    """Encoded RGB sample, or None when it was dropped upstream."""
    pose: ArkitPoseEvent | None
    """ARKit pose sample, or None for unposed or dropped-pose video."""
    depth: DepthSampleEvent | None = None
    """Depth image from this capture, or None when absent."""
    confidence: ConfidenceSampleEvent | None = None
    """Confidence image sharing the depth capture identifier, or None."""
