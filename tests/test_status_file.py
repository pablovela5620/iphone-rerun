"""Tests for the coordinator automation status schema."""

import json

from serde.json import from_json, to_json

from iphone_rerun.app import STATUS_SCHEMA_VERSION, build_status
from iphone_rerun.node_health import (
    NodeHealth,
    StreamHealth,
)
from iphone_rerun.status import (
    AppliedStreamStatus,
    CalibrationStatus,
    CapabilityStatus,
    CoordinatorStatus,
    RecordingStatus,
)
from iphone_rerun.streams import DEPTH_ARKIT, POSE_ARKIT, VIDEO_ULTRAWIDE, VIDEO_WIDE


def test_status_schema_seven_contains_viewer_recording_and_multimodal_health() -> None:
    health: NodeHealth = NodeHealth(
        state="streaming",
        session_id="session",
        node_id="phone",
        stream_epoch=3,
        last_sequence=42,
        sample_count=40,
        keyframe_count=2,
        last_sample_monotonic=8.0,
        approx_rate_hz=29.5,
        local_drops=4,
        observed_drops=2,
        capture_to_send_ms_mean=3.5,
        capture_to_send_ms_max=7.0,
        last_error="",
        thermal_state="fair",
        battery_level=0.75,
        recording=RecordingStatus(
            recording_id="recording-1",
            active=True,
            segment_index=4,
            incomplete=False,
            detail="",
        ),
        capabilities={
            DEPTH_ARKIT: CapabilityStatus(supported=False, detail="no LiDAR")
        },
        calibrations={
            VIDEO_ULTRAWIDE: CalibrationStatus(
                session_id="session",
                stream_epoch=3,
                fx=494.3,
                fy=494.0,
                cx=640.0,
                cy=360.0,
                width=1280,
                height=720,
                parent_stream_id=VIDEO_WIDE,
                parent_from_camera=tuple(float(index) for index in range(16)),
                calibration_id=7,
            )
        },
        applied_configuration={
            DEPTH_ARKIT: AppliedStreamStatus(
                enabled=False,
                supported=False,
                detail="no LiDAR",
            )
        },
        association_matches=30,
        association_video_orphans=2,
        association_pose_orphans=1,
        association_video_evictions=4,
        association_pose_evictions=3,
        streams={
            POSE_ARKIT: StreamHealth(
                stream_epoch=3,
                last_sequence=41,
                sample_count=39,
                observed_drops=1,
                last_sample_monotonic=9.0,
                approx_rate_hz=29.0,
                local_drops=4,
                queue_depth=2,
                reported_rate_hz=30.0,
            )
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
    serialized_keys: set[str] = set(json.loads(serialized))
    assert serialized_keys == {
        "schema_version", "state", "session_id", "node_id", "stream_epoch",
        "last_sequence", "sample_count", "keyframe_count", "last_frame_age_seconds",
        "approx_rate_hz", "local_drops", "observed_drops", "capture_to_send_ms_mean",
        "capture_to_send_ms_max", "receive_to_viewer_ms_mean",
        "receive_to_viewer_ms_max", "last_error", "auto_start",
        "viewer_recording_id", "written_at",
        "streams", "association_matches", "association_video_orphans",
        "association_pose_orphans", "association_video_evictions",
        "association_pose_evictions",
        "logging_dropped_events",
        "capabilities", "applied_configuration", "thermal_state", "battery_level",
        "recording", "calibrations",
    }
    assert status.schema_version == STATUS_SCHEMA_VERSION
    assert status.viewer_recording_id == "viewer-recording-1"
    assert status.state == "streaming"
    assert status.last_frame_age_seconds == 2.0
    assert status.receive_to_viewer_ms_mean == 10.0
    assert status.receive_to_viewer_ms_max == 15.0
    assert status.written_at == 123.0
    assert status.association_matches == 30
    assert set(json.loads(serialized)["streams"][POSE_ARKIT]) == {
        "last_sequence",
        "sample_count",
        "approx_rate_hz",
        "observed_drops",
        "last_frame_age_seconds",
        "stream_epoch", "local_drops", "queue_depth", "reported_rate_hz",
    }
    assert status.streams[POSE_ARKIT].last_sequence == 41
    assert status.streams[POSE_ARKIT].last_frame_age_seconds == 1.0
    assert status.streams[POSE_ARKIT].local_drops == 4
    assert status.capabilities[DEPTH_ARKIT].supported is False
    assert status.applied_configuration[DEPTH_ARKIT].enabled is False
    assert status.thermal_state == "fair"
    assert status.battery_level == 0.75
    assert status.recording.recording_id == "recording-1"
    assert status.recording.active is True
    assert status.calibrations[VIDEO_ULTRAWIDE].calibration_id == 7
    assert status.calibrations[VIDEO_ULTRAWIDE].session_id == "session"
    assert status.calibrations[VIDEO_ULTRAWIDE].stream_epoch == 3
    assert status.calibrations[VIDEO_ULTRAWIDE].width == 1280
    round_tripped: CoordinatorStatus = from_json(CoordinatorStatus, serialized)
    assert round_tripped == status

    legacy_document = json.loads(serialized)
    del legacy_document["calibrations"]
    legacy_status: CoordinatorStatus = from_json(
        CoordinatorStatus,
        json.dumps(legacy_document),
    )
    assert legacy_status.calibrations == {}
