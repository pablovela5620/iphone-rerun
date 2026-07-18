"""Tests for mapping coordinator domain events into one Rerun recording."""

from dataclasses import replace
import json
import math
from pathlib import Path
from typing import Any

import rerun as rr

from iphone_rerun.camera_geometry import BlueprintLayout
from iphone_rerun.dual_logging import DepthMapSnapshot
from iphone_rerun.logging_queue import DisposableEventQueue, LoggingEnvelope
from iphone_rerun.rerun_stream import VideoLogger, _mode_application_id
from iphone_rerun.samples import (
    ArkitPoseEvent,
    AssociatedFrame,
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    MotionAttitudeEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.streams import (
    CameraMode,
    CONFIDENCE_ARKIT,
    DEPTH_ARKIT,
    DEPTH_LIDAR,
    IMU_MOTION,
    POSE_ARKIT,
    POSE_MOTION,
    VIDEO_ULTRAWIDE,
    VIDEO_WIDE,
)
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples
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


def test_dropped_pose_never_delays_or_reroutes_arkit_video() -> None:
    """Every ARKit access unit logs immediately to one mode-stable entity."""
    logger: VideoLogger
    recording: FakeRecording
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    encoded: list[SyntheticSample] = generate_h264_samples(
        width=160,
        height=96,
        fps=2,
        duration_seconds=1.0,
    )
    first: VideoSampleEvent = event(encoded[0], epoch=1, timestamp_ns=10_000_000_000)
    second: VideoSampleEvent = event(encoded[1], epoch=1, timestamp_ns=10_500_000_000)

    logger.log_video(first, camera=CameraMode.ARKIT)
    logger.log_pose(pose_event(capture_id=2, timestamp_ns=10_500_000_000))
    logger.log_video(second, camera=CameraMode.ARKIT)

    video_paths: list[str] = [
        path
        for path, archetype, _static in recording.logs
        if isinstance(archetype, rr.VideoStream)
    ]
    assert video_paths == [
        "synthetic-cam/world/camera/pinhole/video",
        "synthetic-cam/world/camera/pinhole/video",
    ]


def test_late_join_replays_complete_node_snapshot_at_latest_time() -> None:
    """A mid-ARKit viewer receives world, pose, both pinholes, and trajectory."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    logger.log_frame(AssociatedFrame(video=None, pose=pose_event()))
    logger.log_arkit_depth(depth_event(), pose_event())
    recording.logs.clear()
    recording.times.clear()

    logger.replay_static_state()

    assert [path for path, _archetype, _static in recording.logs] == [
        "synthetic-cam/world",
        "synthetic-cam/world/camera",
        "synthetic-cam/world/camera/pinhole",
        "synthetic-cam/world/camera/pinhole_lowres",
        "synthetic-cam/world/trajectory",
    ]
    assert recording.logs[0][2] is True
    assert recording.times == [("video", 0.0)]


def test_ultrawide_mode_clears_stale_arkit_replay() -> None:
    """Late join after a mode switch never receives old ARKit calibration."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    logger.log_pose(pose_event())
    encoded: list[SyntheticSample] = generate_test_h264_samples()
    logger.log_video(
        event(encoded[0], epoch=2, timestamp_ns=11_000_000_000),
        camera=CameraMode.ULTRAWIDE,
    )
    recording.logs.clear()
    recording.times.clear()

    logger.replay_static_state()

    assert recording.logs == []
    assert recording.times == []


def test_trajectory_is_capped_and_relogged_every_sixth_pose() -> None:
    """Trajectory strips are bounded and emitted on the first and sixth poses."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger(trajectory_capacity=3)
    for capture_id in range(1, 14):
        coordinate: float = float(capture_id)
        logger.log_frame(
            AssociatedFrame(
                video=None,
                pose=pose_event(
                    capture_id=capture_id,
                    timestamp_ns=10_000_000_000 + capture_id,
                    translation=(coordinate, coordinate + 1.0, coordinate + 2.0),
                ),
            )
        )

    trajectory_logs: list[rr.LineStrips3D] = [
        archetype
        for path, archetype, _static in recording.logs
        if path == "synthetic-cam/world/trajectory"
    ]
    assert len(trajectory_logs) == 3
    assert trajectory_logs[-1].strips.as_arrow_array().to_pylist() == [
        [[10.0, 11.0, 12.0], [11.0, 12.0, 13.0], [12.0, 13.0, 14.0]]
    ]


def test_pose_state_survives_disposable_queue_saturation() -> None:
    """The newest pose/calibration state has a non-droppable admission path."""
    queue: DisposableEventQueue = DisposableEventQueue(capacity=1)
    imu: ImuSampleEvent = ImuSampleEvent(
        node_id="phone", stream_id=IMU_MOTION, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1,
        clock_domain_id="clock", receive_monotonic=1.0,
        acceleration_xyz=(0.0, 0.0, 1.0), angular_velocity_xyz=(0.0, 0.0, 0.0),
    )
    pose: PoseSampleEvent = pose_event()
    assert queue.put(LoggingEnvelope(imu, "arkit-rgb", 1, 0))

    assert queue.put(LoggingEnvelope(pose, "arkit-rgb", 1, 0))

    admitted = [queue.get(timeout=0.0), queue.get(timeout=0.0)]
    assert any(item is not None and item.event is pose for item in admitted)


def test_video_samples_produce_incremental_rrd_bytes() -> None:
    encoded: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=4, duration_seconds=0.5
    )
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-test")
    logger.log_sample(event(encoded[0], epoch=1, timestamp_ns=10_000_000_000))
    first_chunk: bytes = logger.drain()
    logger.log_sample(event(encoded[1], epoch=1, timestamp_ns=10_250_000_000))
    second_chunk: bytes = logger.drain()
    assert first_chunk
    assert second_chunk


def test_rotate_recording_preserves_old_tail_and_rebuilds_viewer_state() -> None:
    """A capture boundary keeps old bytes and re-emits recording-local state."""
    encoded: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=2, duration_seconds=1.0
    )
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-test")
    logger.drain()
    logger.log_video(
        event(encoded[0], epoch=1, timestamp_ns=10_000_000_000),
        camera=CameraMode.ULTRAWIDE,
    )
    original_recording_id: str = logger.recording_id
    assert logger._blueprints.layouts_by_node == {
        "synthetic-cam": BlueprintLayout(CameraMode.ULTRAWIDE, False)
    }

    rotated_recording_id: str = logger.rotate_recording()

    assert rotated_recording_id != original_recording_id
    assert logger.recording_id == rotated_recording_id
    assert logger._blueprints.layouts_by_node == {}
    assert logger.drain()

    logger.log_video(
        event(encoded[1], epoch=1, timestamp_ns=10_500_000_000),
        camera=CameraMode.ULTRAWIDE,
    )
    assert logger._blueprints.layouts_by_node == {
        "synthetic-cam": BlueprintLayout(CameraMode.ULTRAWIDE, False)
    }
    assert logger.drain()


def test_mode_application_id_maps_every_capture_mode() -> None:
    """Application layouts are stable for every admitted capture mode."""
    assert _mode_application_id("iphone-rerun", CameraMode.ARKIT) == "iphone-rerun-arkit"
    assert _mode_application_id("iphone-rerun", CameraMode.DUAL) == "iphone-rerun-dual"
    assert _mode_application_id("iphone-rerun", CameraMode.ULTRAWIDE) == "iphone-rerun"
    assert _mode_application_id("iphone-rerun", None) == "iphone-rerun"


def test_mode_application_id_preserves_legacy_unknown_mode() -> None:
    """An unknown legacy mode retains the pre-refactor base application id."""
    assert _mode_application_id("iphone-rerun", "vendor-camera") == "iphone-rerun"


def test_unknown_mode_uses_legacy_video_entity_and_fallback_blueprint() -> None:
    """Legacy strings retain the unnamed trailing layout without enum aliasing."""
    encoded: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=2, duration_seconds=0.5
    )
    logger, recording = fake_logger()

    logger.log_video(
        event(encoded[0], epoch=1, timestamp_ns=10_000_000_000),
        camera="vendor-camera",
    )

    assert logger._blueprints.layouts_by_node == {
        "synthetic-cam": BlueprintLayout("vendor-camera", False)
    }
    assert len(recording.blueprints) == 1
    assert recording.logs[-1][0] == "video/synthetic-cam/ultrawide/pinhole/video"


def test_rotations_in_same_mode_share_application_id_with_fresh_recording_ids() -> None:
    """Same-mode captures reuse layout scope while retaining recording identity."""
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-test")
    first_recording_id: str = logger.rotate_recording(CameraMode.DUAL)
    first_application_id: str = logger.recording.get_application_id()
    second_recording_id: str = logger.rotate_recording(CameraMode.DUAL)

    assert first_application_id == "iphone-rerun-test-dual"
    assert logger.recording.get_application_id() == first_application_id
    assert second_recording_id != first_recording_id


def test_epoch_change_keeps_original_node_time_base_and_recording() -> None:
    encoded: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=2, duration_seconds=0.5
    )
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-test")
    recording = logger.recording
    logger.log_sample(event(encoded[0], epoch=1, timestamp_ns=10_000_000_000))
    logger.drain()
    logger.log_sample(event(encoded[0], epoch=2, timestamp_ns=15_000_000_000))
    assert logger._latest_time_seconds == 5.0
    assert logger.recording is recording
    assert logger.drain()


def test_node_blueprint_sent_once_per_camera_mode_not_per_epoch() -> None:
    """One layout per node/camera pair; epoch changes never resend it."""
    logger, recording = fake_logger()
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=2, duration_seconds=1.5,
    )
    logger.log_video(event(samples[0], epoch=1, timestamp_ns=1_000_000_000), camera=CameraMode.ARKIT)
    logger.log_video(event(samples[1], epoch=2, timestamp_ns=2_000_000_000), camera=CameraMode.ARKIT)
    assert len(recording.blueprints) == 1
    logger.log_video(event(samples[2], epoch=3, timestamp_ns=3_000_000_000), camera=CameraMode.ULTRAWIDE)
    assert len(recording.blueprints) == 2
    # A late-joining viewer replays static state and must get the layout too.
    logger.replay_static_state()
    assert len(recording.blueprints) == 3
