"""Tests for per-capture synchronization report persistence."""

import json
from pathlib import Path

from iphone_rerun.status import SyncStatus
from iphone_rerun.sync_report import SyncHistoryEntry, build_sync_report, write_sync_report


def test_sync_report_flags_per_node_quality_and_contains_mapping_history(
    tmp_path: Path,
) -> None:
    """Uncertainty and staleness gate nodes without comparing boot epochs."""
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
        estimate_age_seconds_by_node={"phone-a": 1.0, "phone-b": 151.0},
        history_by_node={
            "phone-a": [
                SyncHistoryEntry(
                    coordinator_ns=100,
                    offset_ns=0,
                    uncertainty_ns=1_000,
                    drift_ppm=0.1,
                )
            ],
            "phone-b": [],
        },
    )
    path: Path = tmp_path / "accepted" / "recording" / "sync_report.json"
    write_sync_report(path, report)
    payload = json.loads(path.read_text())

    assert payload["threshold_ns"] == 33_000_000
    assert payload["target_ns"] == 10_000_000
    assert payload["nodes"]["phone-a"]["samples"] == 8
    assert payload["nodes"]["phone-a"]["history"] == [
        {
            "coordinator_ns": 100,
            "offset_ns": 0,
            "uncertainty_ns": 1_000,
            "drift_ppm": 0.1,
        }
    ]
    assert payload["nodes"]["phone-a"]["stale"] is False
    assert payload["nodes"]["phone-b"]["stale"] is True
    assert "cross_node_delta_ns" not in payload
    assert payload["flagged"] == ["phone-b"]
