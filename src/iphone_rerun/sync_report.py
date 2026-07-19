"""Typed per-capture clock synchronization report persistence."""

from dataclasses import dataclass, field
from pathlib import Path

import serde

from iphone_rerun.atomic_json import write_json_atomic
from iphone_rerun.status import SyncStatus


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
    """Maximum tolerated uncertainty or cross-node delta."""
    target_ns: int
    """Desired synchronization target."""
    nodes: dict[str, SyncReportNode] = field(default_factory=dict)
    """Per-node synchronization measurements."""
    cross_node_delta_ns: dict[str, int] = field(default_factory=dict)
    """Absolute offset differences keyed by sorted node pair."""
    flagged: list[str] = field(default_factory=list)
    """Node identifiers or pair keys exceeding the threshold."""


def build_sync_report(
    *,
    capture_id: str,
    session_id: str,
    written_at: float,
    sync_by_node: dict[str, SyncStatus],
    samples_by_node: dict[str, int],
    threshold_ns: int = 33_000_000,
    target_ns: int = 10_000_000,
) -> SyncReport:
    """Build one deterministic synchronization report."""
    nodes: dict[str, SyncReportNode] = {
        node_id: SyncReportNode(
            offset_ns=sync.offset_ns,
            uncertainty_ns=sync.uncertainty_ns,
            drift_ppm=sync.drift_ppm,
            rtt_min_ms=sync.rtt_min_ms,
            samples=samples_by_node.get(node_id, 0),
            synchronized=sync.synchronized,
        )
        for node_id, sync in sorted(sync_by_node.items())
    }
    cross_node_delta_ns: dict[str, int] = {}
    node_ids: list[str] = list(nodes)
    for left_index, left_node_id in enumerate(node_ids):
        for right_node_id in node_ids[left_index + 1 :]:
            pair: str = f"{left_node_id}|{right_node_id}"
            cross_node_delta_ns[pair] = abs(
                nodes[left_node_id].offset_ns - nodes[right_node_id].offset_ns
            )
    flagged: list[str] = [
        node_id
        for node_id, node in nodes.items()
        if node.uncertainty_ns > threshold_ns
    ]
    flagged.extend(
        pair
        for pair, delta_ns in cross_node_delta_ns.items()
        if delta_ns > threshold_ns
    )
    return SyncReport(
        capture_id=capture_id,
        session_id=session_id,
        written_at=written_at,
        threshold_ns=threshold_ns,
        target_ns=target_ns,
        nodes=nodes,
        cross_node_delta_ns=cross_node_delta_ns,
        flagged=flagged,
    )


def write_sync_report(path: Path, report: SyncReport) -> None:
    """Atomically write a synchronization report to ``path``."""
    write_json_atomic(path, report)
