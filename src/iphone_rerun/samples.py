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
