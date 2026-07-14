"""Tests for immutable coordinator domain events."""

from dataclasses import FrozenInstanceError

import pytest

from iphone_rerun.samples import CalibrationEvent, SampleEventBase, VideoSampleEvent
from iphone_rerun.v1 import calibration_pb2, pose_pb2


def test_calibration_event_factory_preserves_camera_and_report_identity() -> None:
    """A camera protobuf crosses the domain boundary with optional report identity."""
    camera = calibration_pb2.CameraCalibration(
        stream_id="video/ultrawide",
        intrinsics=pose_pb2.CameraIntrinsics(
            fx=494.3, fy=494.0, cx=640.0, cy=360.0, width=1280, height=720,
        ),
        parent_stream_id="video/wide",
        parent_from_camera=[float(index) for index in range(16)],
        calibration_id=7,
    )

    event: CalibrationEvent = CalibrationEvent.from_camera_proto(
        camera,
        node_id="phone",
        session_id="session",
        stream_epoch=3,
    )
    default_identity: CalibrationEvent = CalibrationEvent.from_camera_proto(camera)

    assert event.node_id == "phone"
    assert event.session_id == "session"
    assert event.stream_epoch == 3
    assert event.stream_id == "video/ultrawide"
    assert event.intrinsics_fx_fy_cx_cy == pytest.approx((494.3, 494.0, 640.0, 360.0))
    assert event.resolution_wh == (1280, 720)
    assert event.parent_stream_id == "video/wide"
    assert event.parent_from_camera == tuple(float(index) for index in range(16))
    assert event.calibration_id == 7
    assert (default_identity.node_id, default_identity.session_id, default_identity.stream_epoch) == ("", "", 0)


def test_video_sample_inherits_frozen_slotted_identity() -> None:
    """Concrete samples retain immutable shared identity behavior."""
    event: VideoSampleEvent = VideoSampleEvent(
        node_id="phone",
        stream_id="video/rear",
        session_id="session",
        stream_epoch=1,
        sequence=2,
        capture_id=3,
        source_timestamp_ns=4,
        clock_domain_id="clock",
        receive_monotonic=5.0,
        keyframe=True,
        codec_config_id=6,
        payload=b"frame",
        send_timestamp_ns=7,
    )

    assert isinstance(event, SampleEventBase)
    assert not hasattr(event, "__dict__")
    with pytest.raises(FrozenInstanceError):
        event.sequence = 9
