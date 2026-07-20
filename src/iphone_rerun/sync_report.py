"""Typed per-capture clock synchronization report persistence."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import serde

from iphone_rerun.atomic_json import write_json_atomic
from iphone_rerun.clock_map import ClockSync
from iphone_rerun.time_sync import TIME_SYNC_MAX_SAMPLE_AGE


SYNC_STALE_AFTER_SECONDS: Final[float] = TIME_SYNC_MAX_SAMPLE_AGE / 1_000_000_000.0
"""Maximum report age for a node's final published estimate."""


def _serialize_sync_history(history: list[ClockSync]) -> list[dict[str, int | float]]:
    """Serialize clock values with the established history field names."""
    return [
        {
            "coordinator_ns": sync.anchor_coordinator_ns,
            "offset_ns": sync.offset_ns,
            "uncertainty_ns": sync.uncertainty_ns,
            "drift_ppm": sync.drift_ppm,
        }
        for sync in history
    ]


def _deserialize_sync_history(value: list[dict[str, Any]]) -> list[ClockSync]:
    """Parse report history entries into canonical clock values."""
    return [
        ClockSync(
            offset_ns=int(entry["offset_ns"]),
            uncertainty_ns=int(entry["uncertainty_ns"]),
            drift_ppm=float(entry["drift_ppm"]),
            synchronized=True,
            anchor_coordinator_ns=int(entry["coordinator_ns"]),
        )
        for entry in value
    ]


@serde.serde
@dataclass(frozen=True, slots=True)
class SyncReportNode:
    """Final synchronization quality for one capture participant."""

    sync: ClockSync = serde.field(flatten=True)
    """Canonical final node-to-coordinator clock mapping."""
    estimate_age_seconds: float | None
    """Age of the final estimate when the report was built."""
    stale: bool
    """Whether the final estimate is absent or older than the freshness bound."""
    history: list[ClockSync] = serde.field(
        default_factory=list,
        serializer=_serialize_sync_history,
        deserializer=_deserialize_sync_history,
    )
    """Bounded affine mappings published while this capture was active."""

    @property
    def offset_ns(self) -> int:
        """Return the final additive node-to-coordinator offset."""
        return self.sync.offset_ns

    @property
    def uncertainty_ns(self) -> int:
        """Return the final estimated mapping uncertainty."""
        return self.sync.uncertainty_ns

    @property
    def drift_ppm(self) -> float:
        """Return the final additive-offset slope."""
        return self.sync.drift_ppm

    @property
    def rtt_min_ms(self) -> float:
        """Return the final minimum observed round-trip latency."""
        return self.sync.rtt_min_ms

    @property
    def samples(self) -> int:
        """Return the final retained estimator sample count."""
        return self.sync.samples

    @property
    def synchronized(self) -> bool:
        """Return whether the node completed a valid exchange."""
        return self.sync.synchronized


@serde.serde
@dataclass(frozen=True, slots=True)
class SyncReport:
    """Clock alignment summary written beside accepted capture data."""

    capture_id: str
    """Coordinator-generated capture identifier."""
    session_id: str
    """Coordinator process session identifier."""
    written_at: float
    """Unix timestamp at report write."""
    threshold_ns: int
    """Maximum tolerated per-node mapping uncertainty."""
    target_ns: int
    """Desired synchronization target."""
    nodes: dict[str, SyncReportNode] = field(default_factory=dict)
    """Per-node synchronization measurements."""
    flagged: list[str] = field(default_factory=list)
    """Node identifiers with excessive uncertainty or stale estimates."""


def build_sync_report(
    *,
    capture_id: str,
    session_id: str,
    written_at: float,
    sync_by_node: dict[str, ClockSync],
    estimate_age_seconds_by_node: dict[str, float] | None = None,
    history_by_node: dict[str, list[ClockSync]] | None = None,
    threshold_ns: int = 33_000_000,
    target_ns: int = 10_000_000,
) -> SyncReport:
    """Build one deterministic synchronization report."""
    ages: dict[str, float] = estimate_age_seconds_by_node or {}
    histories: dict[str, list[ClockSync]] = history_by_node or {}
    nodes: dict[str, SyncReportNode] = {
        node_id: SyncReportNode(
            sync=sync,
            estimate_age_seconds=ages.get(node_id),
            stale=(
                not sync.synchronized
                or ages.get(node_id) is None
                or ages[node_id] > SYNC_STALE_AFTER_SECONDS
            ),
            history=list(histories.get(node_id, [])),
        )
        for node_id, sync in sorted(sync_by_node.items())
    }
    flagged: list[str] = [
        node_id
        for node_id, node in nodes.items()
        if node.uncertainty_ns > threshold_ns or node.stale
    ]
    return SyncReport(
        capture_id=capture_id,
        session_id=session_id,
        written_at=written_at,
        threshold_ns=threshold_ns,
        target_ns=target_ns,
        nodes=nodes,
        flagged=flagged,
    )


def write_sync_report(path: Path, report: SyncReport) -> None:
    """Atomically write a synchronization report to ``path``."""
    write_json_atomic(path, report)
