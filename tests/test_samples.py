"""Tests for immutable coordinator domain events."""

from dataclasses import FrozenInstanceError

import pytest

from iphone_rerun.samples import (
    ArkitPoseEvent,
    CalibrationEvent,
    MotionAttitudeEvent,
    SampleEventBase,
    VideoSampleEvent,
    pose_event_from_proto,
)
from iphone_rerun.v1 import calibration_pb2, common_pb2, pose_pb2


def test_pose_factory_selects_honest_stream_variant() -> None:
    """The protobuf boundary maps each pose stream to its measured domain shape."""
    identity: common_pb2.SampleIdentity = common_pb2.SampleIdentity(
        node_id="phone",
        stream_id="pose/arkit",
        session_id="session",
        stream_epoch=1,
        sequence=2,
        capture_id=3,
        source_timestamp_ns=4,
        clock_domain_id="clock",
    )
    arkit_proto: pose_pb2.PoseSample = pose_pb2.PoseSample(
        identity=identity,
        world=pose_pb2.WorldPose(
            translation_x=1.0,
            translation_y=2.0,
            translation_z=3.0,
            quaternion_w=1.0,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=100.0,
                fy=101.0,
                cx=50.0,
                cy=51.0,
                width=192,
                height=108,
            ),
        ),
    )
    motion_proto: pose_pb2.PoseSample = pose_pb2.PoseSample(
        identity=identity,
        attitude=pose_pb2.DeviceAttitude(quaternion_w=1.0),
    )
    motion_proto.identity.stream_id = "pose/motion"

    arkit: ArkitPoseEvent | MotionAttitudeEvent = pose_event_from_proto(
        arkit_proto,
        receive_monotonic=5.0,
        admission_camera="arkit-rgb",
        control_generation=6,
    )
    motion: ArkitPoseEvent | MotionAttitudeEvent = pose_event_from_proto(motion_proto)

    assert isinstance(arkit, ArkitPoseEvent)
    assert arkit.translation == (1.0, 2.0, 3.0)
    assert arkit.intrinsics_fx_fy_cx_cy == (100.0, 101.0, 50.0, 51.0)
    assert arkit.resolution_wh == (192, 108)
    assert (arkit.receive_monotonic, arkit.admission_camera, arkit.control_generation) == (
        5.0,
        "arkit-rgb",
        6,
    )
    assert isinstance(motion, MotionAttitudeEvent)
    assert motion.quaternion_xyzw == (0.0, 0.0, 0.0, 1.0)


def test_calibration_event_factory_preserves_camera_and_report_identity() -> None:
    """A camera protobuf crosses the domain boundary with optional report identity."""
    camera = calibration_pb2.CameraCalibration(
        stream_id="video/ultrawide",
        intrinsics=pose_pb2.CameraIntrinsics(
            fx=494.3, fy=494.0, cx=640.0, cy=360.0, width=1280, height=720,
        ),
        parent_stream_id="video/wide",
        parent_from_camera=calibration_pb2.Mat4(
            values=[float(index) for index in range(16)]
        ),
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
