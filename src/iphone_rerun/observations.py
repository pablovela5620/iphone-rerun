"""Typed durable live-observation sidecars used by reconciliation."""

from dataclasses import dataclass, field
from pathlib import Path

import serde
from serde.json import from_json

from iphone_rerun.atomic_json import write_json_atomic


@serde.serde
@dataclass(frozen=True, slots=True, order=True)
class ObservedIdentity:
    """Strict identity of one live sample admitted by the coordinator."""

    node_id: str
    """Stable source node."""
    stream_id: str
    """Logical stream identifier."""
    epoch: int
    """Stream epoch."""
    sequence: int
    """Sequence within the stream epoch."""
    capture_id: int
    """Cross-stream capture identity."""
    source_timestamp_ns: int
    """Native source timestamp used for report ranges."""


@serde.serde
@dataclass(frozen=True, slots=True)
class LiveObservationSidecar:
    """Live identities observed during one coordinator process session."""

    schema_version: int = 1
    """Sidecar schema version."""
    session_id: str = ""
    """Coordinator process session identifier."""
    recording_id: str = ""
    """Node-owned recording identifier, when reported."""
    identities: list[ObservedIdentity] = field(default_factory=list)
    """Strict identities admitted to the disposable live path."""


def write_live_observations(path: Path, sidecar: LiveObservationSidecar) -> None:
    """Atomically write and synchronize a pyserde observation sidecar."""
    write_json_atomic(path, sidecar)


def read_live_observations(path: Path) -> LiveObservationSidecar | None:
    """Read a sidecar, returning None for malformed or missing JSON."""
    try:
        return from_json(LiveObservationSidecar, path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, KeyError):
        return None
