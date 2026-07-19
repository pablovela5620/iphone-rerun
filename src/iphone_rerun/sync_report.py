"""Typed per-capture clock synchronization report persistence."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import serde

from iphone_rerun.atomic_json import write_json_atomic
from iphone_rerun.status import SyncStatus
from iphone_rerun.time_sync import TIME_SYNC_MAX_SAMPLE_AGE


SYNC_STALE_AFTER_SECONDS: Final[float] = TIME_SYNC_MAX_SAMPLE_AGE / 1_000_000_000.0
"""Maximum report age for a node's final published estimate."""


@serde.serde
@dataclass(frozen=True, slots=True)
class SyncHistoryEntry:
    """One published affine mapping retained during a capture."""

    coordinator_ns: int
    """Coordinator monotonic anchor for this mapping."""
    offset_ns: int
    """Additive node-to-coordinator offset at the anchor."""
    uncertainty_ns: int
    """Estimated mapping uncertainty at publication."""
    drift_ppm: float
    """Additive-offset slope in parts per million."""


@serde.serde
@dataclass(frozen=True, slots=True)
class SyncReportNode:
    """Final synchronization quality for one capture participant."""

    offset_ns: int
    """Additive node-to-coordinator clock offset."""
    uncertainty_ns: int
    """Estimated mapping uncertainty."""
    drift_ppm: float
    """Least-squares additive-offset drift."""
    rtt_min_ms: float
    """Minimum observed round-trip latency."""
    samples: int
    """Probe samples retained by the estimator."""
    synchronized: bool
    """Whether the node completed a valid exchange."""
    estimate_age_seconds: float | None
    """Age of the final estimate when the report was built."""
    stale: bool
    """Whether the final estimate is absent or older than the freshness bound."""
    history: list[SyncHistoryEntry] = field(default_factory=list)
    """Bounded affine mappings published while this capture was active."""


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
    sync_by_node: dict[str, SyncStatus],
    samples_by_node: dict[str, int],
    estimate_age_seconds_by_node: dict[str, float] | None = None,
    history_by_node: dict[str, list[SyncHistoryEntry]] | None = None,
    threshold_ns: int = 33_000_000,
    target_ns: int = 10_000_000,
) -> SyncReport:
    """Build one deterministic synchronization report."""
    ages: dict[str, float] = estimate_age_seconds_by_node or {}
    histories: dict[str, list[SyncHistoryEntry]] = history_by_node or {}
    nodes: dict[str, SyncReportNode] = {
        node_id: SyncReportNode(
            offset_ns=sync.offset_ns,
            uncertainty_ns=sync.uncertainty_ns,
            drift_ppm=sync.drift_ppm,
            rtt_min_ms=sync.rtt_min_ms,
            samples=samples_by_node.get(node_id, 0),
            synchronized=sync.synchronized,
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
