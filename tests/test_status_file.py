"""Tests for the coordinator automation status schema."""

from iphone_rerun.app import STATUS_SCHEMA_VERSION, status_payload
from iphone_rerun.server import NodeHealth


def test_status_schema_two_contains_truthful_health_and_latency() -> None:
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
    )
    payload: dict[str, object] = status_payload(
        health,
        auto_start=True,
        receive_to_viewer_ms=[5.0, 15.0],
        now_monotonic=10.0,
        written_at=123.0,
    )
    assert set(payload) == {
        "schema_version", "state", "session_id", "node_id", "stream_epoch",
        "last_sequence", "sample_count", "keyframe_count", "last_frame_age_seconds",
        "approx_rate_hz", "local_drops", "observed_drops", "capture_to_send_ms_mean",
        "capture_to_send_ms_max", "receive_to_viewer_ms_mean",
        "receive_to_viewer_ms_max", "last_error", "auto_start", "written_at",
    }
    assert payload["schema_version"] == STATUS_SCHEMA_VERSION
    assert payload["state"] == "streaming"
    assert payload["last_frame_age_seconds"] == 2.0
    assert payload["receive_to_viewer_ms_mean"] == 10.0
    assert payload["receive_to_viewer_ms_max"] == 15.0
    assert payload["written_at"] == 123.0
