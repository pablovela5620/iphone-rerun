"""Typed coordinator automation status schema."""

from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias

import serde

from iphone_rerun.clock_map import ClockSync

ThermalStatus: TypeAlias = Literal["unspecified", "nominal", "fair", "serious", "critical"]


@serde.serde
@dataclass(frozen=True, slots=True)
class CapabilityStatus:
    """Status-file form of one advertised stream capability."""

    supported: bool
    """Whether the node can produce this stream."""
    detail: str
    """Human-readable capability detail."""


@serde.serde
@dataclass(frozen=True, slots=True)
class AppliedStreamStatus:
    """Status-file form of one applied stream configuration."""

    enabled: bool
    """Whether the stream is currently enabled."""
    supported: bool
    """Whether the node supports the stream."""
    detail: str
    """Human-readable application detail."""


@serde.serde
@dataclass(frozen=True, slots=True)
class StreamStatus:
    """Status-file snapshot for one logical stream."""

    stream_epoch: int
    """Latest node-reported or accepted stream epoch."""
    last_sequence: int
    """Most recent accepted sequence."""
    sample_count: int
    """Accepted samples in this coordinator session."""
    approx_rate_hz: float
    """Approximate receive rate over the rolling stream window."""
    observed_drops: int
    """Sequence gaps, duplicates, and stale-session samples."""
    last_frame_age_seconds: float | None
    """Age of the newest accepted sample, or None before one arrives."""
    local_drops: int
    """Node-reported bounded-queue drops for this stream."""
    queue_depth: int
    """Latest node-reported queue depth."""
    reported_rate_hz: float
    """Latest node-reported production rate."""


@serde.serde
@dataclass(frozen=True, slots=True)
class RecordingStatus:
    """Status-file form of node-owned local recording state."""

    recording_id: str
    """Stable node-generated recording identifier."""
    active: bool
    """Whether local recording is active."""
    segment_index: int
    """Currently open or most recent segment index."""
    incomplete: bool
    """Whether recording has a known gap or recovery candidate."""
    detail: str
    """Machine-readable incomplete-state detail."""


@serde.serde
@dataclass(frozen=True, slots=True)
class CalibrationStatus:
    """Status-file form of one stream's latest camera calibration."""

    session_id: str
    """Coordinator session for which this calibration is valid."""
    stream_epoch: int
    """Capture epoch for which this calibration is valid."""
    fx: float
    """Horizontal focal length in pixels."""
    fy: float
    """Vertical focal length in pixels."""
    cx: float
    """Horizontal principal point in pixels."""
    cy: float
    """Vertical principal point in pixels."""
    width: int
    """Streamed image width."""
    height: int
    """Streamed image height."""
    parent_stream_id: str
    """Reference video stream, or empty for the rig root."""
    parent_from_camera: tuple[float, ...]
    """Column-major camera-to-parent transform, or empty."""
    calibration_id: int
    """Node-owned calibration revision."""


SyncStatus: TypeAlias = ClockSync
"""Status-boundary alias for the canonical node clock mapping."""


def _serialize_sync_status(sync: ClockSync) -> dict[str, int | float | bool]:
    """Serialize only the legacy schema-eight synchronization fields."""
    return {
        "offset_ns": sync.offset_ns,
        "uncertainty_ns": sync.uncertainty_ns,
        "drift_ppm": sync.drift_ppm,
        "rtt_min_ms": sync.rtt_min_ms,
        "synchronized": sync.synchronized,
    }


def _deserialize_sync_status(value: dict[str, Any]) -> ClockSync:
    """Parse a schema-eight synchronization entry into ``ClockSync``."""
    return ClockSync(
        offset_ns=int(value["offset_ns"]),
        uncertainty_ns=int(value["uncertainty_ns"]),
        drift_ppm=float(value["drift_ppm"]),
        rtt_min_ms=float(value["rtt_min_ms"]),
        synchronized=bool(value["synchronized"]),
    )


@serde.serde
@dataclass(frozen=True, slots=True)
class CaptureStatus:
    """Coordinator-owned session capture boundary."""

    active: bool
    """Whether the session capture is currently active."""
    started_at: float | None
    """Unix timestamp at capture start, or None while inactive."""
    capture_id: str
    """Coordinator-generated identifier for this or the latest capture."""


@serde.serde
@dataclass(frozen=True, slots=True)
class NodeStatus:
    """Complete schema-eight status entry for one persistent node."""

    state: str
    """Coordinator-derived lifecycle state for this node."""
    model: str
    """Device model reported during handshake."""
    camera: str
    """Capture source reported during handshake."""
    stream_epoch: int
    """Most recent stream epoch."""
    last_sequence: int
    """Most recent accepted or reported video sequence."""
    sample_count: int
    """Accepted video samples in this coordinator session."""
    keyframe_count: int
    """Accepted video keyframes in this coordinator session."""
    last_frame_age_seconds: float | None
    """Age of the newest video sample, or None before one arrives."""
    approx_rate_hz: float
    """Approximate video receive rate over the rolling sample window."""
    local_drops: int
    """Node-reported bounded-queue drops for the active epoch."""
    observed_drops: int
    """Sequence gaps and stale-session samples observed by the coordinator."""
    capture_to_send_ms_mean: float
    """Rolling mean capture-to-send latency in milliseconds."""
    capture_to_send_ms_max: float
    """Rolling maximum capture-to-send latency in milliseconds."""
    receive_to_viewer_ms_mean: float
    """Rolling mean receive-to-viewer handoff latency in milliseconds."""
    receive_to_viewer_ms_max: float
    """Rolling maximum receive-to-viewer handoff latency in milliseconds."""
    last_error: str
    """Latest node or protocol error."""
    streams: dict[str, StreamStatus]
    """Per-logical-stream receive and sequence health."""
    capabilities: dict[str, CapabilityStatus]
    """Capabilities advertised by the node."""
    applied_configuration: dict[str, AppliedStreamStatus]
    """Latest full configuration applied by the node."""
    thermal_state: ThermalStatus
    """Latest node thermal state."""
    battery_level: float
    """Battery fraction, or negative one when unavailable."""
    recording: RecordingStatus
    """Latest node-owned device-local recording state."""
    sync: SyncStatus = serde.field(
        serializer=_serialize_sync_status,
        deserializer=_deserialize_sync_status,
    )
    """Latest node-source to coordinator clock mapping."""
    association_matches: int = 0
    """Exact ARKit video/pose capture-key matches."""
    association_video_orphans: int = 0
    """Currently pending ARKit videos without pose."""
    association_pose_orphans: int = 0
    """Currently pending ARKit poses without video."""
    association_video_evictions: int = 0
    """Video orphans evicted from bounded verification state."""
    association_pose_evictions: int = 0
    """Pose orphans evicted from bounded verification state."""
    logging_dropped_events: int = 0
    """Disposable live-logging events dropped by the bounded worker queue."""
    calibrations: dict[str, CalibrationStatus] = field(default_factory=dict)
    """Latest camera calibrations keyed by video stream id."""


@serde.serde
@dataclass(frozen=True, slots=True)
class CoordinatorStatus:
    """Complete schema-version-eight coordinator status-file document."""

    schema_version: int
    """Version of the status-file schema."""
    state: str
    """Coordinator aggregate: waiting, capturing, or idle."""
    session_id: str
    """Coordinator process session identifier."""
    capture: CaptureStatus
    """Coordinator-owned capture boundary."""
    auto_start: bool
    """Whether handshake-triggered capture is enabled."""
    viewer_recording_id: str
    """Rerun recording identifier receiving the current capture."""
    written_at: float
    """Unix time at which the status snapshot was written."""
    nodes: dict[str, NodeStatus]
    """Persistent per-node status entries keyed by stable node identifier."""
