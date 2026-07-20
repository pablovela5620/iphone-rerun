"""Dual-camera calibration and blueprint upgrade Rerun tests."""

from dataclasses import replace
from typing import Any

import pytest
import rerun as rr
from simplecv.camera_parameters import PinholeParameters
from simplecv.rerun_custom_types import PinholeWithDistortion
from simplecv.rig import CameraSensor, Rig

from iphone_rerun.camera_geometry import BlueprintLayout
from iphone_rerun.dual_logging import DepthMapSnapshot
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.samples import (
    AssociatedFrame,
    DepthSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.streams import (
    CameraMode,
    DEPTH_LIDAR,
    VIDEO_ULTRAWIDE,
    VIDEO_WIDE,
)
from iphone_rerun.synthetic import SyntheticSample
from support import (
    FakeRecording,
    calibration_event,
    depth_event,
    event,
    fake_logger,
    generate_test_h264_samples,
    pose_event,
)


def test_unposed_video_and_calibration_use_per_camera_sibling_entities() -> None:
    """Dual cameras keep sibling paths while explicit frames connect the rig."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    transform: tuple[float, ...] = (
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        -0.014, 0.0, 0.0, 1.0,
    )
    logger.on_calibration(calibration_event(
        node_id="synthetic-cam",
        session_id="session",
        stream_epoch=1,
        stream_id=VIDEO_ULTRAWIDE,
        intrinsics_fx_fy_cx_cy=(494.3, 494.0, 640.0, 360.0),
        resolution_wh=(1280, 720),
        parent_stream_id="video/wide",
        parent_from_camera=transform,
        calibration_id=1,
    ))
    encoded: list[SyntheticSample] = generate_test_h264_samples()
    logger.log_video(
        event(encoded[0], epoch=1, timestamp_ns=10_000_000_000),
        camera=CameraMode.DUAL,
    )

    rig: Rig = logger.rigs.descriptor("synthetic-cam").rig
    ultrawide: CameraSensor = rig.calibration.cameras[0]
    assert isinstance(ultrawide.pinhole, PinholeParameters)
    assert ultrawide.index == 1
    assert ultrawide.pinhole.extrinsics.world_t_cam.tolist() == pytest.approx([-0.014, 0.0, 0.0])

    ultrawide_logs: list[tuple[Any, bool]] = [
        (archetype, static)
        for path, archetype, static in recording.logs
        if path == "world/rig_00/cam_01/pinhole"
    ]
    assert any(
        isinstance(archetype, PinholeWithDistortion) and not static
        for archetype, static in ultrawide_logs
    )
    rig_transform: rr.Transform3D = next(
        archetype
        for path, archetype, _static in recording.logs
        if path == "world/rig_00/cam_01"
        and isinstance(archetype, rr.Transform3D)
    )
    assert rig_transform.translation.as_arrow_array().to_pylist()[0] == pytest.approx(
        [-0.014, 0.0, 0.0]
    )
    assert rig_transform.relation.as_arrow_array().to_pylist() == [
        rr.TransformRelation.ParentFromChild.value
    ]
    assert next(
        static
        for path, archetype, static in recording.logs
        if path == "world/rig_00/cam_01" and isinstance(archetype, rr.Transform3D)
    ) is True
    # Video logs one level below the camera entity so the Pinhole is an
    # ancestor — required for the 3D rig view to project the image plane.
    assert not any(
        isinstance(archetype, rr.VideoStream) for archetype, _static in ultrawide_logs
    )
    video_logs: list[Any] = [
        archetype
        for path, archetype, _static in recording.logs
        if path == "world/rig_00/cam_01/pinhole/video"
    ]
    assert any(isinstance(archetype, rr.VideoStream) for archetype in video_logs)


def test_dual_lidar_depth_before_calibration_upgrades_and_late_join_replays_layout() -> None:
    """Depth is visible immediately without claiming geometry before calibration."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    logger.log_lidar_depth(depth_event(stream_id=DEPTH_LIDAR, width=256, height=192))

    paths: list[str] = [path for path, _archetype, _static in recording.logs]
    assert "world/rig_00/cam_00/pinhole_lowres" not in paths
    assert paths.count("world/rig_00/cam_00/pinhole_lowres/depth") == 1
    assert len(recording.blueprints) == 1
    assert logger._blueprints.layouts_by_node["synthetic-cam"] == BlueprintLayout(
        "synthetic-cam", "rig_00", CameraMode.DUAL, True
    )
    assert logger._dual.last_depth_by_node["synthetic-cam"] == DepthMapSnapshot(
        width=256,
        height=192,
        source_timestamp_ns=10_000_000_000,
        session_id="session",
        stream_epoch=1,
        control_generation=0,
    )

    recording.logs.clear()
    recording.blueprints.clear()
    logger.replay_static_state()

    assert [path for path, _archetype, _static in recording.logs] == ["world", "world/rig_00"]
    assert len(recording.blueprints) == 1


def test_dual_lidar_calibration_backfills_scaled_pinhole_at_depth_timestamp() -> None:
    """Late depth calibration scales its reference geometry to the remembered map."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    sample: DepthSampleEvent = depth_event(
        stream_id=DEPTH_LIDAR,
        width=320,
        height=240,
        timestamp_ns=12_000_000_000,
    )
    logger.log_lidar_depth(sample)
    logger.on_calibration(calibration_event(
        node_id="synthetic-cam",
        session_id="session",
        stream_epoch=1,
        stream_id=DEPTH_LIDAR,
        intrinsics_fx_fy_cx_cy=(1000.0, 900.0, 731.25, 411.5),
        resolution_wh=(1600, 1200),
        parent_stream_id="",
        parent_from_camera=(),
        calibration_id=7,
    ))

    paths: list[str] = [path for path, _archetype, _static in recording.logs]
    assert paths.count("world/rig_00/cam_00/pinhole_lowres") == 1
    wrapped_pinhole: PinholeWithDistortion = next(
        archetype
        for path, archetype, _static in recording.logs
        if path == "world/rig_00/cam_00/pinhole_lowres"
        and isinstance(archetype, PinholeWithDistortion)
    )
    pinhole: rr.Pinhole = wrapped_pinhole.pinhole
    assert pinhole.image_from_camera.as_arrow_array().to_pylist()[0] == pytest.approx([
        200.0, 0.0, 0.0, 0.0, 180.0, 0.0, 146.25, 82.3, 1.0,
    ])
    assert pinhole.resolution.as_arrow_array().to_pylist() == [[320.0, 240.0]]
    assert recording.times[-1] == ("video", 0.0)


def test_interleaved_dual_video_preserves_depth_blueprint_upgrade() -> None:
    """Dual video after depth does not downgrade and resend the blueprint."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    logger.on_calibration(calibration_event(
        node_id="synthetic-cam", session_id="session", stream_epoch=1,
        stream_id=VIDEO_WIDE, intrinsics_fx_fy_cx_cy=(640.0, 600.0, 640.0, 360.0),
        resolution_wh=(1280, 720), parent_stream_id="", parent_from_camera=(),
        calibration_id=1,
    ))
    encoded: list[SyntheticSample] = generate_test_h264_samples()
    video: VideoSampleEvent = replace(
        event(encoded[0], epoch=1, timestamp_ns=10_000_000_000),
        stream_id=VIDEO_WIDE,
    )

    logger.log_video(video, camera=CameraMode.DUAL)
    logger.log_lidar_depth(depth_event(stream_id=DEPTH_LIDAR))
    logger.log_video(replace(video, sequence=2, capture_id=2), camera=CameraMode.DUAL)
    logger.log_video(replace(video, sequence=3, capture_id=3), camera=CameraMode.DUAL)

    assert len(recording.blueprints) == 2
    assert logger._blueprints.layouts_by_node["synthetic-cam"] == BlueprintLayout(
        "synthetic-cam", "rig_00", CameraMode.DUAL, True
    )


def test_dual_lidar_replay_resends_lowres_pinhole_and_depth_layout() -> None:
    """Late join restores dual LiDAR calibration and its upgraded blueprint."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    logger.on_calibration(calibration_event(
        node_id="synthetic-cam", session_id="session", stream_epoch=1,
        stream_id=DEPTH_LIDAR, intrinsics_fx_fy_cx_cy=(640.0, 600.0, 640.0, 360.0),
        resolution_wh=(1280, 720), parent_stream_id="", parent_from_camera=(),
        calibration_id=1,
    ))
    encoded: list[SyntheticSample] = generate_test_h264_samples()
    wide_sample: VideoSampleEvent = event(
        encoded[0], epoch=1, timestamp_ns=10_000_000_000
    )
    wide_sample = replace(wide_sample, stream_id=VIDEO_WIDE)
    logger.log_video(wide_sample, camera=CameraMode.DUAL)
    logger.log_lidar_depth(depth_event(stream_id=DEPTH_LIDAR))
    recording.logs.clear()
    recording.blueprints.clear()

    logger.replay_static_state()

    assert [path for path, _archetype, _static in recording.logs] == [
        "world",
        "world/rig_00",
        "world/rig_00/cam_00/pinhole_lowres",
    ]
    assert len(recording.blueprints) == 1


def test_subpixel_autofocus_jitter_does_not_relog_pinhole() -> None:
    """Whole-pixel calibration dedup suppresses small autofocus changes."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()

    logger.log_frame(
        AssociatedFrame(
            video=None,
            pose=pose_event(intrinsics=(1500.1, 1500.1, 960.1, 540.1)),
        )
    )
    logger.log_frame(
        AssociatedFrame(
            video=None,
            pose=pose_event(
                capture_id=2,
                timestamp_ns=10_033_000_000,
                intrinsics=(1500.4, 1500.4, 960.4, 540.4),
            ),
        )
    )

    pinhole_logs: list[tuple[str, Any, bool]] = [
        log
        for log in recording.logs
        if log[0] == "world/rig_00/cam_00/pinhole"
    ]
    assert len(pinhole_logs) == 1
