"""Tests for the clean-break schema-eight coordinator status document."""

import json

import pytest
from serde import SerdeError
from serde.json import from_json, to_json

from iphone_rerun.app import STATUS_SCHEMA_VERSION, build_status
from iphone_rerun.node_health import (
    CoordinatorHealth,
    HealthState,
    NodeHealth,
    StreamHealth,
)
from iphone_rerun.status import (
    CaptureStatus,
    CoordinatorStatus,
    RecordingStatus,
    SyncStatus,
)
from iphone_rerun.streams import POSE_ARKIT


def _node(state: HealthState, *, offset_ns: int) -> NodeHealth:
    """Build one representative persistent node health entry."""
    return NodeHealth(
        state=state,
        session_id="session",
        node_id="phone",
        model="iPhone",
        camera="rear-dual",
        stream_epoch=3,
        last_sequence=42,
        sample_count=40,
        keyframe_count=2,
        last_sample_monotonic=8.0,
        approx_rate_hz=29.5,
        recording=RecordingStatus(
            recording_id="recording-1",
            active=state == "streaming",
            segment_index=4,
            incomplete=False,
            detail="",
        ),
        sync=SyncStatus(
            offset_ns=offset_ns,
            uncertainty_ns=100,
            drift_ppm=0.25,
            rtt_min_ms=0.0002,
            synchronized=True,
        ),
        streams={
            POSE_ARKIT: StreamHealth(
                stream_epoch=3,
                last_sequence=41,
                sample_count=39,
                last_sample_monotonic=9.0,
            )
        },
    )


def test_schema_eight_contains_two_nodes_and_no_legacy_top_level_fields() -> None:
    """Per-node state, including disconnect history, lives only below nodes."""
    health: CoordinatorHealth = CoordinatorHealth(
        state="capturing",
        session_id="session",
        capture=CaptureStatus(active=True, started_at=100.0, capture_id="capture-1"),
        nodes={
            "phone-a": _node("streaming", offset_ns=-500),
            "phone-b": _node("disconnected", offset_ns=250),
        },
    )

    status: CoordinatorStatus = build_status(
        health,
        auto_start=True,
        viewer_recording_id="viewer-recording-1",
        receive_to_viewer_ms=[5.0, 15.0],
        now_monotonic=10.0,
        written_at=123.0,
    )
    serialized: str = to_json(status)
    document = json.loads(serialized)

    assert set(document) == {
        "schema_version",
        "state",
        "session_id",
        "capture",
        "viewer_recording_id",
        "auto_start",
        "written_at",
        "nodes",
    }
    assert status.schema_version == STATUS_SCHEMA_VERSION == 8
    assert status.state == "capturing"
    assert status.capture.capture_id == "capture-1"
    assert set(status.nodes) == {"phone-a", "phone-b"}
    assert set(document["nodes"]["phone-a"]) == {
        "state",
        "model",
        "camera",
        "stream_epoch",
        "last_sequence",
        "sample_count",
        "keyframe_count",
        "last_frame_age_seconds",
        "approx_rate_hz",
        "local_drops",
        "observed_drops",
        "capture_to_send_ms_mean",
        "capture_to_send_ms_max",
        "receive_to_viewer_ms_mean",
        "receive_to_viewer_ms_max",
        "last_error",
        "streams",
        "capabilities",
        "applied_configuration",
        "thermal_state",
        "battery_level",
        "recording",
        "calibrations",
        "association_matches",
        "association_video_orphans",
        "association_pose_orphans",
        "association_video_evictions",
        "association_pose_evictions",
        "logging_dropped_events",
        "sync",
    }
    assert set(document["nodes"]["phone-a"]["sync"]) == {
        "offset_ns",
        "uncertainty_ns",
        "drift_ppm",
        "rtt_min_ms",
        "synchronized",
    }
    assert status.nodes["phone-b"].state == "disconnected"
    assert status.nodes["phone-a"].sync.offset_ns == -500
    assert status.nodes["phone-a"].streams[POSE_ARKIT].last_frame_age_seconds == 1.0
    assert from_json(CoordinatorStatus, serialized) == status


def test_schema_eight_rejects_a_schema_seven_flat_document() -> None:
    """Old top-level node fields fail deserialization instead of being shimmed."""
    legacy: str = json.dumps({
        "schema_version": 7,
        "state": "streaming",
        "session_id": "session",
        "node_id": "phone",
    })

    with pytest.raises((SerdeError, ValueError, TypeError, KeyError)):
        from_json(CoordinatorStatus, legacy)
