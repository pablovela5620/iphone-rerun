"""Depth, confidence, and low-resolution pinhole Rerun mapping tests."""

from dataclasses import replace
from typing import Any

import pytest
import rerun as rr
from simplecv.rerun_custom_types import PinholeWithDistortion

from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.samples import (
    AssociatedFrame,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.streams import (
    CONFIDENCE_ARKIT,
    DEPTH_ARKIT,
    IMU_MOTION,
    VIDEO_WIDE,
)
from iphone_rerun.synthetic import SyntheticSample
from support import (
    FakeBinaryStream,
    FakeRecording,
    SampleCommon,
    calibration_event,
    depth_event,
    event,
    fake_logger,
    generate_test_h264_samples,
    pose_event,
)


def test_imu_depth_and_confidence_map_to_rig_schema_entity_paths() -> None:
    """Multimodal events use peer IMU and low-resolution camera paths."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    common: SampleCommon = dict(
        node_id="phone", session_id="session", stream_epoch=1, sequence=1,
        capture_id=1, source_timestamp_ns=1, clock_domain_id="mach_absolute",
        receive_monotonic=1.0,
    )
    logger.log_imu(
        ImuSampleEvent(
            **common, stream_id=IMU_MOTION,
            acceleration_xyz=(1.0, 2.0, 3.0),
            angular_velocity_xyz=(4.0, 5.0, 6.0),
        )
    )
    arkit_depth: DepthSampleEvent = DepthSampleEvent(
            **common, stream_id=DEPTH_ARKIT, width=2, height=1,
            row_stride_bytes=4, unit_scale=0.001, invalid_value=0,
            data=b"\xe8\x03\x00\x00",
    )
    logger.log_arkit_depth(
        arkit_depth,
        replace(pose_event(capture_id=1), node_id="phone"),
    )
    logger.log_confidence(
        ConfidenceSampleEvent(
            **common, stream_id=CONFIDENCE_ARKIT, width=2, height=1,
            row_stride_bytes=2, data=b"\x00\x02",
        ),
        associated_with_depth=True,
    )

    scalar_paths: list[str] = [
        path for path, archetype, _static in recording.logs if isinstance(archetype, rr.Scalars)
    ]
    assert scalar_paths[:6] == [
        "world/rig_00/imu_00/accel/x", "world/rig_00/imu_00/accel/y", "world/rig_00/imu_00/accel/z",
        "world/rig_00/imu_00/gyro/x", "world/rig_00/imu_00/gyro/y", "world/rig_00/imu_00/gyro/z",
    ]
    series_styles: list[tuple[str, rr.SeriesLines, bool]] = [
        (path, archetype, static)
        for path, archetype, static in recording.logs
        if isinstance(archetype, rr.SeriesLines)
    ]
    assert len(series_styles) == 6
    assert all(static for _path, _archetype, static in series_styles)
    assert len({style.colors.as_arrow_array().to_pylist()[0] for _path, style, _static in series_styles}) == 1
    paths: list[str] = [path for path, _archetype, _static in recording.logs]
    assert "world/rig_00/cam_00/pinhole_lowres/depth" in paths
    assert "world/rig_00/cam_00/pinhole_lowres/confidence" in paths


def test_depth_logs_deduplicated_scaled_lowres_pinhole() -> None:
    """Associated depth uses depth-sized intrinsics and reacts to video calibration."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    logger.log_pose(pose_event())

    logger.log_arkit_depth(depth_event(), pose_event())
    logger.log_arkit_depth(
        depth_event(capture_id=2),
        pose_event(capture_id=2),
    )

    lowres_logs: list[rr.Pinhole] = [
        archetype.pinhole
        for path, archetype, _static in recording.logs
        if path == "world/rig_00/cam_00/pinhole_lowres"
        and isinstance(archetype, PinholeWithDistortion)
    ]
    assert len(lowres_logs) == 1
    assert lowres_logs[0].image_from_camera.as_arrow_array().to_pylist() == [
        [200.0, 0.0, 0.0, 0.0, pytest.approx(266.6666667), 0.0, 128.0, 96.0, 1.0]
    ]
    assert lowres_logs[0].resolution.as_arrow_array().to_pylist() == [[256.0, 192.0]]

    logger.log_pose(pose_event(capture_id=3, intrinsics=(1501.0, 1501.0, 961.0, 541.0)))
    third_pose: PoseSampleEvent = pose_event(
        capture_id=3, intrinsics=(1501.0, 1501.0, 961.0, 541.0)
    )
    logger.log_arkit_depth(
        depth_event(capture_id=3),
        third_pose,
    )

    lowres_logs = [
        archetype
        for path, archetype, _static in recording.logs
        if path == "world/rig_00/cam_00/pinhole_lowres"
    ]
    assert len(lowres_logs) == 2


def test_delayed_depth_uses_capture_matched_pose_without_regressing_replay_time() -> None:
    """Late depth N uses K(N) while replay keeps pose N+1 at its own time."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    first_pose: PoseSampleEvent = pose_event(
        capture_id=1,
        timestamp_ns=10_000_000_000,
        intrinsics=(1200.0, 1200.0, 900.0, 500.0),
    )
    second_pose: PoseSampleEvent = pose_event(
        capture_id=2,
        timestamp_ns=11_000_000_000,
        intrinsics=(1800.0, 1800.0, 960.0, 540.0),
    )
    logger.log_pose(first_pose)
    logger.log_pose(second_pose)

    logger.log_arkit_depth(
        depth_event(capture_id=1, timestamp_ns=10_000_000_000),
        first_pose,
    )

    lowres_logs: list[rr.Pinhole] = [
        archetype.pinhole
        for path, archetype, _static in recording.logs
        if path == "world/rig_00/cam_00/pinhole_lowres"
        and isinstance(archetype, PinholeWithDistortion)
    ]
    assert lowres_logs[-1].image_from_camera.as_arrow_array().to_pylist() == [
        [
            160.0,
            0.0,
            0.0,
            0.0,
            pytest.approx(213.3333333),
            0.0,
            120.0,
            pytest.approx(88.8888889),
            1.0,
        ]
    ]
    assert logger._arkit.replay_by_node["synthetic-cam"].time_seconds == 1.0


def test_depth_before_pose_backfills_pinhole_at_depth_time() -> None:
    """The exact pose arrival hook supplies calibration for already-logged depth."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    depth: DepthSampleEvent = depth_event(timestamp_ns=10_000_000_000)
    pose: PoseSampleEvent = pose_event(timestamp_ns=10_100_000_000)
    logger.log_arkit_depth(depth, None)
    assert not any(
            path == "world/rig_00/cam_00/pinhole_lowres"
        for path, _archetype, _static in recording.logs
    )
    logger.log_pose(pose)

    logger.log_depth_pinhole(depth, pose)

    assert recording.logs[-1][0] == "world/rig_00/cam_00/pinhole_lowres"
    assert recording.times[-1] == ("video", 0.0)
    assert logger._arkit.replay_by_node["synthetic-cam"].time_seconds == pytest.approx(0.1)


def test_rotate_recording_clears_lowres_pinhole_dedupe_state() -> None:
    """A fresh recording re-emits an otherwise identical low-res calibration."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    logger.log_pose(pose_event())
    logger.log_arkit_depth(depth_event(), pose_event())
    logger.rotate_recording()
    rotated_recording: FakeRecording = FakeRecording()
    logger.replace_recording(rotated_recording, FakeBinaryStream())
    logger.log_pose(pose_event())
    logger.log_arkit_depth(depth_event(), pose_event())

    assert [
        path
        for path, _archetype, _static in rotated_recording.logs
            if path == "world/rig_00/cam_00/pinhole_lowres"
        ] == ["world/rig_00/cam_00/pinhole_lowres"]


def test_unassociated_depth_stays_under_lowres_camera_path() -> None:
    """Depth can precede geometry without leaving the rig camera tree."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    logger.on_calibration(calibration_event(
        node_id="synthetic-cam",
        session_id="session",
        stream_epoch=1,
        stream_id=VIDEO_WIDE,
        intrinsics_fx_fy_cx_cy=(640.0, 600.0, 640.0, 360.0),
        resolution_wh=(1280, 720),
        parent_stream_id="",
        parent_from_camera=(),
        calibration_id=1,
    ))
    logger.log_arkit_depth(
        DepthSampleEvent(
            node_id="phone", stream_id=DEPTH_ARKIT, session_id="session",
            stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1,
            clock_domain_id="mach_absolute", receive_monotonic=1.0,
            width=1, height=1, row_stride_bytes=2, unit_scale=0.001,
            invalid_value=0, data=b"\xe8\x03",
        ),
        None,
    )
    assert recording.logs[-1][0] == "world/rig_01/cam_00/pinhole_lowres/depth"


def test_known_pose_and_intrinsics_log_exact_rerun_components() -> None:
    """Canonical ARKit values map without axis, unit, or matrix changes."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    encoded: list[SyntheticSample] = generate_test_h264_samples()
    video: VideoSampleEvent = event(
        encoded[0],
        epoch=1,
        timestamp_ns=10_000_000_000,
    )

    logger.log_frame(AssociatedFrame(video=video, pose=pose_event()))

    logged: dict[str, tuple[Any, bool]] = {
        path: (archetype, static) for path, archetype, static in recording.logs
    }
    world: rr.ViewCoordinates = logged["world"][0]
    transform: rr.Transform3D = logged["world/rig_00"][0]
    wrapped_pinhole: PinholeWithDistortion = logged["world/rig_00/cam_00/pinhole"][0]
    pinhole: rr.Pinhole = wrapped_pinhole.pinhole
    assert wrapped_pinhole.distortion is None
    assert logged["world"][1] is True
    assert world.coordinates.tolist() == rr.ViewCoordinates.RIGHT_HAND_Y_UP.coordinates.tolist()
    assert transform.translation.as_arrow_array().to_pylist() == [[1.0, 2.0, 3.0]]
    assert transform.quaternion.as_arrow_array().to_pylist()[0] == pytest.approx(
        [0.0, 2**-0.5, 0.0, 2**-0.5]
    )
    assert pinhole.image_from_camera.as_arrow_array().to_pylist() == [
        [1500.0, 0.0, 0.0, 0.0, 1500.0, 0.0, 960.0, 540.0, 1.0]
    ]
    assert pinhole.resolution.as_arrow_array().to_pylist() == [[1920.0, 1080.0]]
    assert pinhole.camera_xyz.as_arrow_array().to_pylist() == [[3, 1, 6]]
    assert pinhole.image_plane_distance.as_arrow_array().to_pylist() == pytest.approx(
        [0.3]
    )
    assert isinstance(
        logged["world/rig_00/cam_00/pinhole/video"][0],
        rr.VideoStream,
    )
