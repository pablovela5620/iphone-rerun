"""Immutable capture-report snapshots and accepted-artifact persistence."""

from dataclasses import dataclass
from pathlib import Path

from iphone_rerun.clock_map import ClockSync
from iphone_rerun.status import CaptureStatus
from iphone_rerun.sync_report import SyncReport, build_sync_report, write_sync_report


@dataclass(frozen=True, slots=True)
class CaptureReportSnapshot:
    """All data required to write one stopped or shutting-down capture report."""

    capture: CaptureStatus
    """Active capture boundary whose synchronization data is reported."""
    session_id: str
    """Coordinator process session identifier."""
    written_at: float
    """Unix timestamp captured atomically with report inputs."""
    sync_by_node: dict[str, ClockSync]
    """Final canonical mappings keyed by capture participant."""
    estimate_age_seconds_by_node: dict[str, float]
    """Final estimate ages keyed by node identifier."""
    history_by_node: dict[str, tuple[ClockSync, ...]]
    """Bounded mapping histories keyed by node identifier."""
    recording_ids: frozenset[str]
    """Accepted recording directories receiving the report sidecar."""


@dataclass(frozen=True, slots=True)
class SyncReportWriter:
    """Write synchronization reports beside accepted recording artifacts."""

    accepted_root: Path
    """Accepted recording tree owned by the transfer layer."""

    def write(self, snapshot: CaptureReportSnapshot) -> None:
        """Write one deterministic report beside every known recording."""
        report: SyncReport = build_sync_report(
            capture_id=snapshot.capture.capture_id,
            session_id=snapshot.session_id,
            written_at=snapshot.written_at,
            sync_by_node=snapshot.sync_by_node,
            estimate_age_seconds_by_node=snapshot.estimate_age_seconds_by_node,
            history_by_node={
                node_id: list(history)
                for node_id, history in snapshot.history_by_node.items()
            },
        )
        for recording_id in snapshot.recording_ids:
            write_sync_report(
                self.accepted_root / recording_id / "sync_report.json",
                report,
            )
