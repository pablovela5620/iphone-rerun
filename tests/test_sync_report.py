"""Tests for per-capture synchronization report persistence."""

import json
from pathlib import Path

from iphone_rerun.status import SyncStatus
from iphone_rerun.sync_report import build_sync_report, write_sync_report


def test_sync_report_contains_deltas_and_flags_threshold_violations(
    tmp_path: Path,
) -> None:
    """Large uncertainty and cross-node offset delta remain explicit."""
    report = build_sync_report(
        capture_id="capture-1",
        session_id="session-1",
        written_at=123.0,
        sync_by_node={
            "phone-a": SyncStatus(
                offset_ns=0,
                uncertainty_ns=1_000,
                drift_ppm=0.1,
                rtt_min_ms=0.002,
                synchronized=True,
            ),
            "phone-b": SyncStatus(
                offset_ns=40_000_000,
                uncertainty_ns=34_000_000,
                drift_ppm=-0.2,
                rtt_min_ms=68.0,
                synchronized=True,
            ),
        },
        samples_by_node={"phone-a": 8, "phone-b": 4},
    )
    path: Path = tmp_path / "accepted" / "recording" / "sync_report.json"
    write_sync_report(path, report)
    payload = json.loads(path.read_text())

    assert payload["threshold_ns"] == 33_000_000
    assert payload["target_ns"] == 10_000_000
    assert payload["nodes"]["phone-a"]["samples"] == 8
    assert payload["cross_node_delta_ns"] == {"phone-a|phone-b": 40_000_000}
    assert payload["flagged"] == ["phone-b", "phone-a|phone-b"]
