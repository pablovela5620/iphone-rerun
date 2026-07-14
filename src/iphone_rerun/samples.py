"""Domain events accepted by coordinator consumers."""

from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class VideoSampleEvent:
    """One accepted H.264 video sample, independent of protobuf types."""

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
    keyframe: bool
    """Whether the H.264 access unit is independently decodable."""
    codec_config_id: int
    """Encoder configuration generation."""
    payload: bytes
    """One complete Annex-B H.264 access unit."""
    send_timestamp_ns: int
    """Node-clock timestamp when the sample was handed to gRPC."""
    receive_monotonic: float
    """Coordinator monotonic time when the sample was received."""


@dataclass(slots=True, frozen=True)
class PoseSampleEvent:
    """One accepted ARKit camera pose and calibration sample."""

    node_id: str
    """Stable identifier of the sending sensor node."""
    stream_id: str
    """Logical pose stream identifier within the node."""
    session_id: str
    """Coordinator process session stamped by the node."""
    stream_epoch: int
    """ARKit world-tracking run containing this sample."""
    sequence: int
    """Per-epoch pose sequence number starting at one."""
    capture_id: int
    """Capture identifier shared with video from the same ARFrame."""
    source_timestamp_ns: int
    """ARFrame capture time in the node clock domain."""
    clock_domain_id: str
    """Identifier of the node clock domain."""
    translation: tuple[float, float, float]
    """Camera position in the node-local ARKit world, in meters."""
    quaternion_xyzw: tuple[float, float, float, float]
    """Camera-to-world rotation quaternion in xyzw order."""
    intrinsics_fx_fy_cx_cy: tuple[float, float, float, float]
    """Focal lengths and top-left-origin principal point, in pixels."""
    resolution_wh: tuple[int, int]
    """Native capture resolution as width and height."""
    receive_monotonic: float
    """Coordinator monotonic time when the sample was received."""


@dataclass(slots=True, frozen=True)
class AssociatedFrame:
    """One capture with whichever independently transported sides arrived."""

    video: VideoSampleEvent | None
    """Encoded RGB sample, or None when it was dropped upstream."""
    pose: PoseSampleEvent | None
    """ARKit pose sample, or None for unposed or dropped-pose video."""
