"""Domain events accepted by coordinator consumers."""

from dataclasses import dataclass, field

from iphone_rerun.v1 import calibration_pb2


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
            parent_from_camera=tuple(camera.parent_from_camera),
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
    admission_camera: str = field(default="", kw_only=True)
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


@dataclass(slots=True, frozen=True)
class PoseSampleEvent(SampleEventBase):
    """One accepted full ARKit pose or orientation-only motion sample."""

    translation: tuple[float, float, float] | None
    """Measured ARKit camera position in meters; absent for motion attitude."""
    quaternion_xyzw: tuple[float, float, float, float]
    """Camera-to-world rotation quaternion in xyzw order."""
    intrinsics_fx_fy_cx_cy: tuple[float, float, float, float] | None
    """ARKit focal lengths and principal point, absent for motion attitude."""
    resolution_wh: tuple[int, int] | None
    """ARKit capture resolution, absent for motion attitude."""


@dataclass(slots=True, frozen=True)
class ImuSampleEvent(SampleEventBase):
    """One accepted raw accelerometer and gyroscope sample."""

    acceleration_xyz: tuple[float, float, float]
    """Raw acceleration in g along the device x, y, and z axes."""
    angular_velocity_xyz: tuple[float, float, float]
    """Raw angular velocity in radians per second along x, y, and z."""


@dataclass(slots=True, frozen=True)
class DepthSampleEvent(SampleEventBase):
    """One accepted little-endian uint16 millimeter depth image."""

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
    """Row-major uint16 little-endian image bytes."""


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


@dataclass(slots=True, frozen=True)
class AssociatedFrame:
    """One capture with whichever independently transported sides arrived."""

    video: VideoSampleEvent | None
    """Encoded RGB sample, or None when it was dropped upstream."""
    pose: PoseSampleEvent | None
    """ARKit pose sample, or None for unposed or dropped-pose video."""
    depth: DepthSampleEvent | None = None
    """Depth image from this capture, or None when absent."""
    confidence: ConfidenceSampleEvent | None = None
    """Confidence image sharing the depth capture identifier, or None."""
