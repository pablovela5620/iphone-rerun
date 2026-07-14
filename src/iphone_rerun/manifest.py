"""Typed pyserde mirror of the device-owned V4 recording manifest."""

from dataclasses import dataclass, field
from typing import Literal, TypeAlias

import serde

SegmentState: TypeAlias = Literal[
    "open", "sealed", "upload_partial", "verified", "recovery_needed"
]


@serde.serde
@dataclass(frozen=True, slots=True)
class ManifestRange:
    """Inclusive integer range."""

    first: int
    """First observed value."""
    last: int
    """Last observed value."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ManifestTimeRange:
    """Inclusive recorder-monotonic time range."""

    start: int
    """First recorder-monotonic timestamp."""
    end: int
    """Last recorder-monotonic timestamp."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ManifestChannel:
    """One stream/epoch summary inside a segment."""

    stream_id: str
    """Logical stream identifier."""
    epoch: int
    """Stream epoch."""
    sequence_range: ManifestRange
    """Inclusive sequence range."""
    count: int
    """Messages written for this channel."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ManifestSegment:
    """One immutable or active device-local MCAP segment."""

    index: int
    """Monotonic segment index."""
    segment_id: str
    """Stable segment identifier."""
    state: SegmentState
    """Lifecycle state."""
    byte_size: int
    """Current or sealed byte length."""
    sha256: str
    """Whole-file hash when sealed."""
    time_range: ManifestTimeRange | None = None
    """Recorder-monotonic log-time range."""
    channels: list[ManifestChannel] = field(default_factory=list)
    """Per-stream/epoch sequence summaries."""
    calibration_versions: list[str] = field(default_factory=list)
    """Calibration versions embedded in this segment."""
    config_versions: list[str] = field(default_factory=list)
    """Configuration versions embedded in this segment."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ManifestSession:
    """Coordinator session attached to the recording."""

    session_id: str
    """Coordinator session identifier."""
    epochs: list[int] = field(default_factory=list)
    """Stream epochs observed during the session."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ManifestGap:
    """Exact authoritative recording gap."""

    stream_id: str
    """Affected logical stream."""
    epoch: int
    """Affected stream epoch."""
    first_sequence: int
    """First sequence not recorded."""
    last_sequence: int
    """Last sequence not recorded."""
    count: int
    """Number of dropped samples represented by the range."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ManifestError:
    """Truthful device recording error."""

    kind: str
    """Machine-readable error category."""
    detail: str
    """Human-readable detail."""
    gap: ManifestGap | None = None
    """Exact sample gap when applicable."""


@serde.serde
@dataclass(frozen=True, slots=True)
class RecordingManifest:
    """Coordinator-side typed mirror of ``manifest.json``."""

    manifest_schema_version: int
    """Device manifest schema version."""
    recording_id: str
    """Node-owned recording UUID."""
    node_id: str
    """Stable source node identifier."""
    sessions: list[ManifestSession] = field(default_factory=list)
    """Coordinator sessions attached to this recording."""
    applied_configuration: str = "{}"
    """Applied capture configuration snapshot encoded as JSON text."""
    capabilities: str = "{}"
    """Runtime capability snapshot encoded as JSON text."""
    clock_id: str = ""
    """Authoritative native clock identifier."""
    time_basis: str = "recorder_monotonic_ns"
    """MCAP log-time basis declaration."""
    segments: list[ManifestSegment] = field(default_factory=list)
    """Ordered recording segments."""
    errors: list[ManifestError] = field(default_factory=list)
    """Truthful recording failures and exact gaps."""
    complete: bool = False
    """Whether recording finalization completed without a latched failure."""
