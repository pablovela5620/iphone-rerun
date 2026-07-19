"""Tests for recovery-cycle soak assertions."""

import importlib
import sys
import time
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


def test_soak_selection_excludes_persistently_disconnected_nodes() -> None:
    """Only live entries become advancement or recovery targets."""
    snapshot: CoordinatorStatus = status("session-1", 7)
    streaming_node = snapshot.nodes["phone-1"]
    snapshot = replace(
        snapshot,
        nodes={
            "phone-a": streaming_node,
            "phone-b": replace(streaming_node, stream_epoch=8),
            "phone-offline": replace(streaming_node, state="disconnected"),
        },
    )

    assert soak.live_node_ids(snapshot) == ("phone-a", "phone-b")
    assert soak.streaming_node_ids(snapshot) == ("phone-a", "phone-b")


def test_recovery_waits_for_every_previously_streaming_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Independent sample baselines prevent one fast node masking another."""
    initial: CoordinatorStatus = status("session-1", 7)
    node = replace(initial.nodes["phone-1"], last_frame_age_seconds=0.1)

    def snapshot(phone_a_samples: int, phone_b_samples: int) -> CoordinatorStatus:
        """Build one fresh two-node recovery observation."""
        return replace(
            initial,
            written_at=time.time(),
            nodes={
                "phone-a": replace(node, sample_count=phone_a_samples),
                "phone-b": replace(node, sample_count=phone_b_samples),
            },
        )

    observations: list[CoordinatorStatus] = [
        snapshot(100, 100),
        snapshot(111, 105),
        snapshot(112, 111),
    ]
    reads: int = 0

    def read_observation() -> CoordinatorStatus:
        """Return successive snapshots and expose how many were required."""
        nonlocal reads
        observation: CoordinatorStatus = observations[reads]
        reads += 1
        return observation

    monkeypatch.setattr(soak, "read_status", read_observation)
    monkeypatch.setattr(soak.time, "sleep", lambda _seconds: None)

    recovered: CoordinatorStatus = soak.wait_for_streaming(
        minimum_new_samples=10,
        required_node_ids=("phone-a", "phone-b"),
    )

    assert reads == 3
    assert recovered.nodes["phone-a"].sample_count == 112
    assert recovered.nodes["phone-b"].sample_count == 111
