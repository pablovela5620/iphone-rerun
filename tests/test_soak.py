"""Tests for recovery-cycle soak assertions."""

import importlib
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest
from serde.json import to_json

from iphone_rerun.app import STATUS_SCHEMA_VERSION, build_status
from iphone_rerun.node_health import CoordinatorHealth, NodeHealth
from iphone_rerun.status import CaptureStatus, CoordinatorStatus, RecordingStatus

SCRIPTS_DIR: Path = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
try:
    soak: ModuleType = importlib.import_module("soak")
finally:
    sys.path.remove(str(SCRIPTS_DIR))


def status(session_id: str, stream_epoch: int) -> CoordinatorStatus:
    """Build the status fields used by cycle validation."""
    node: NodeHealth = NodeHealth(
        state="streaming",
        session_id=session_id,
        node_id="phone-1",
        stream_epoch=stream_epoch,
        last_sequence=100,
        sample_count=100,
        keyframe_count=4,
        last_sample_monotonic=0.9,
        approx_rate_hz=30.0,
        local_drops=0,
        observed_drops=0,
        capture_to_send_ms_mean=2.0,
        capture_to_send_ms_max=3.0,
        last_error="",
        streams={},
        capabilities={},
        applied_configuration={},
        thermal_state="unspecified",
        battery_level=-1.0,
        recording=RecordingStatus(
            recording_id="recording-1",
            active=True,
            segment_index=1,
            incomplete=False,
            detail="",
        ),
    )
    health: CoordinatorHealth = CoordinatorHealth(
        state="capturing",
        session_id=session_id,
        capture=CaptureStatus(active=True, started_at=1.0, capture_id="capture-1"),
        nodes={"phone-1": node},
    )
    return build_status(
        health,
        auto_start=True,
        viewer_recording_id="viewer-recording-1",
        receive_to_viewer_ms=[1.0, 2.0],
        now_monotonic=1.0,
        written_at=1.0,
    )


def test_app_relaunch_requires_a_different_epoch() -> None:
    """Recovery is not successful if the relaunched app reused its epoch."""
    before: CoordinatorStatus = status("session-1", 7)
    after: CoordinatorStatus = status("session-1", 7)

    with pytest.raises(AssertionError, match="epoch did not change"):
        soak.validate_recovery("app-relaunch", before, after)

    soak.validate_recovery("app-relaunch", before, status("session-1", 99))


def test_coordinator_restart_requires_a_different_session() -> None:
    """Recovery is not successful if the coordinator session was reused."""
    before: CoordinatorStatus = status("session-1", 7)
    after: CoordinatorStatus = status("session-1", 8)

    with pytest.raises(AssertionError, match="session id did not change"):
        soak.validate_recovery("coordinator-restart", before, after)


def test_read_status_deserializes_the_complete_typed_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A complete status file is returned as the shared boundary type."""
    expected: CoordinatorStatus = status("session-1", 7)
    status_file: Path = tmp_path / "status.json"
    status_file.write_text(to_json(expected))
    monkeypatch.setattr(soak, "STATUS_FILE", status_file)

    actual: CoordinatorStatus | None = soak.read_status()

    assert actual == expected


def test_read_status_tolerates_torn_invalid_and_wrong_schema_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient writes and incompatible snapshots are treated as absent."""
    status_file: Path = tmp_path / "status.json"
    monkeypatch.setattr(soak, "STATUS_FILE", status_file)
    incompatible: CoordinatorStatus = replace(status("session-1", 7), schema_version=999)

    for contents in ("{", "{}", to_json(incompatible)):
        status_file.write_text(contents)
        assert soak.read_status() is None
