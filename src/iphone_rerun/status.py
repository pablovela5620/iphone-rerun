"""Typed coordinator automation status schema."""

from dataclasses import dataclass

import serde


@serde.serde
@dataclass(frozen=True, slots=True)
class StreamStatus:
    """Status-file snapshot for one logical stream."""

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


@serde.serde
@dataclass(frozen=True, slots=True)
class CoordinatorStatus:
    """Complete schema-version-two coordinator status-file document."""

    schema_version: int
    """Version of the status-file schema."""
    state: str
    """Coordinator-derived lifecycle state."""
    session_id: str
    """Coordinator process session identifier."""
    node_id: str
    """Stable sensor-node identifier."""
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
    auto_start: bool
    """Whether handshake-triggered capture is enabled."""
    written_at: float
    """Unix time at which the status snapshot was written."""
    streams: dict[str, StreamStatus]
    """Per-logical-stream receive and sequence health."""
