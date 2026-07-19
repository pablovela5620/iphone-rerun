"""Tests for mapping coordinator domain events into one Rerun recording."""

from dataclasses import replace
import json
import math
from pathlib import Path
from threading import Lock
from typing import Any

import numpy as np
import rerun as rr
from simplecv.camera_parameters import PinholeParameters
from simplecv.rig import CameraSensor, Rig, RigPoseStream

from iphone_rerun.camera_geometry import BlueprintLayout, pose_matrix
from iphone_rerun.clock_map import ClockRegistry, ClockSync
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


def test_rig_registration_uses_join_order_and_static_identity_metadata() -> None:
    """Joined phones receive stable rig indices while metadata retains identity."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()

    first_rig: str = logger.register_node("phone-b", CameraMode.DUAL)
    second_rig: str = logger.register_node("phone-a", CameraMode.ARKIT)

    assert first_rig == "rig_00"
    assert second_rig == "rig_01"
    assert logger.register_node("phone-b", CameraMode.DUAL) == first_rig
    assert isinstance(logger.rigs.descriptor("phone-b").rig, Rig)
    assert logger.rigs.descriptor("phone-b").rig.index == 0
    assert [path for path, _archetype, _static in recording.logs] == [
        "world",
        "world/rig_00",
        "world/rig_01",
    ]
    assert all(static for _path, _archetype, static in recording.logs)
    metadata: rr.AnyValues = recording.logs[1][1]
    fields: dict[str, object] = {
        str(batch.component_descriptor()): batch.as_arrow_array().to_pylist()[0]
        for batch in metadata.as_component_batches()
    }
    assert fields == {
        "schema_version": "iphone-rerun-rig:v1",
        "node_id": "phone-b",
        "mode": "rear-dual",
        "reference": "cam_00",
        "num_cameras": 2,
    }


def test_arkit_pose_populates_simplecv_camera_and_pose_surfaces() -> None:
    """On-wire ARKit calibration and motion populate the canonical rig types."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()

    logger.log_pose(pose_event(translation=(1.0, 2.0, 3.0)))

    rig: Rig = logger.rigs.descriptor("synthetic-cam").rig
    camera: CameraSensor = rig.calibration.cameras[0]
    assert isinstance(camera, CameraSensor)
    assert isinstance(camera.pinhole, PinholeParameters)
    assert camera.index == 0
    assert camera.name == "arkit"
    assert camera.pinhole.intrinsics.width == 1920
    assert camera.pinhole.intrinsics.height == 1080
    assert isinstance(rig.pose_stream, RigPoseStream)
    assert rig.pose_stream.world_t_rig.tolist() == [[1.0, 2.0, 3.0]]


def test_pose_matrix_composes_translation_and_xyzw_rotation() -> None:
    """The shared pose helper produces the canonical homogeneous transform."""
    transform_4x4 = pose_matrix(
        (1.0, 2.0, 3.0),
        (0.0, 0.0, 2**-0.5, 2**-0.5),
    )

    np.testing.assert_allclose(transform_4x4[:3, 3], [1.0, 2.0, 3.0])
    np.testing.assert_allclose(
        transform_4x4[:3, :3],
        [[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]],
        atol=1e-12,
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
        "world/rig_00/cam_00/pinhole/video",
        "world/rig_00/cam_00/pinhole/video",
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
        "world",
        "world/rig_00",
        "world/rig_00",
        "world/rig_00/cam_00/pinhole",
        "world/rig_00/cam_00/pinhole_lowres",
        "world/rig_00/trajectory",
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

    assert [path for path, _archetype, _static in recording.logs] == ["world", "world/rig_00"]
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
        if path == "world/rig_00/trajectory"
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
        "synthetic-cam": BlueprintLayout("synthetic-cam", "rig_00", CameraMode.ULTRAWIDE, False)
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
        "synthetic-cam": BlueprintLayout("synthetic-cam", "rig_00", CameraMode.ULTRAWIDE, False)
    }
    assert logger.drain()


def test_mode_application_id_maps_every_capture_mode() -> None:
    """Application layouts encode the sorted multiset of admitted node modes."""
    assert _mode_application_id("iphone-rerun", []) == "iphone-rerun"
    assert _mode_application_id("iphone-rerun", [CameraMode.ARKIT]) == "iphone-rerun-arkit"
    assert _mode_application_id("iphone-rerun", [CameraMode.DUAL, CameraMode.ARKIT]) == "iphone-rerun-arkit+dual"
    assert _mode_application_id(
        "iphone-rerun", [CameraMode.DUAL, CameraMode.ARKIT, CameraMode.DUAL]
    ) == "iphone-rerun-arkit+dual+dual"
    assert _mode_application_id("iphone-rerun", [CameraMode.ULTRAWIDE]) == "iphone-rerun-ultrawide"


def test_mode_application_id_preserves_legacy_unknown_mode() -> None:
    """An unknown legacy mode receives an explicit multiset token."""
    assert _mode_application_id("iphone-rerun", ["vendor-camera"]) == "iphone-rerun-legacy"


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
        "synthetic-cam": BlueprintLayout("synthetic-cam", "rig_00", "vendor-camera", False)
    }
    assert len(recording.blueprints) == 1
    assert recording.logs[-1][0] == "world/rig_00/cam_00/pinhole/video"


def test_rotations_in_same_mode_share_application_id_with_fresh_recording_ids() -> None:
    """Same-mode captures reuse layout scope while retaining recording identity."""
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-test")
    first_recording_id: str = logger.rotate_recording([CameraMode.DUAL])
    first_application_id: str = logger.recording.get_application_id()
    second_recording_id: str = logger.rotate_recording([CameraMode.DUAL])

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


def test_clock_offsets_map_two_nodes_onto_one_shared_timeline() -> None:
    """Synchronized node clocks share the first mapped sample as time zero."""
    recording: FakeRecording = FakeRecording()
    registry: ClockRegistry = ClockRegistry()
    registry.set_sync("phone-a", ClockSync(offset_ns=5_000_000_000, uncertainty_ns=1_000_000))
    registry.set_sync("phone-b", ClockSync(offset_ns=-2_000_000_000, uncertainty_ns=2_000_000))
    logger: VideoLogger = VideoLogger(
        recording=recording,
        stream=FakeBinaryStream(),
        _lock=Lock(),
        application_id="iphone-rerun-test",
        _recording_id="fake-recording",
        clock_registry=registry,
    )
    samples: list[SyntheticSample] = generate_test_h264_samples()

    logger.log_video(
        replace(event(samples[0], epoch=1, timestamp_ns=10_000_000_000), node_id="phone-a"),
        camera=CameraMode.ARKIT,
    )
    logger.log_video(
        replace(event(samples[0], epoch=1, timestamp_ns=17_250_000_000), node_id="phone-b"),
        camera=CameraMode.DUAL,
    )

    assert recording.times == [("video", 0.0), ("video", 0.25)]


def test_unsynchronized_nodes_use_stable_arrival_anchoring() -> None:
    """Fallback mappings retain each node's first receive-to-source offset."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    common: dict[str, Any] = {
        "stream_id": IMU_MOTION,
        "session_id": "session",
        "stream_epoch": 1,
        "sequence": 1,
        "capture_id": 1,
        "clock_domain_id": "clock",
        "acceleration_xyz": (0.0, 0.0, 1.0),
        "angular_velocity_xyz": (0.0, 0.0, 0.0),
    }

    logger.log_imu(
        ImuSampleEvent(**common, node_id="phone-a", source_timestamp_ns=10, receive_monotonic=100.0)
    )
    logger.log_imu(
        ImuSampleEvent(**common, node_id="phone-b", source_timestamp_ns=900, receive_monotonic=100.25)
    )
    logger.log_imu(
        ImuSampleEvent(**common, node_id="phone-a", source_timestamp_ns=500_000_010, receive_monotonic=999.0)
    )

    assert recording.times == [("video", 0.0), ("video", 0.25), ("video", 0.5)]


def test_sync_scalars_log_once_per_mapping_update() -> None:
    """Repeated samples do not duplicate unchanged synchronization diagnostics."""
    recording: FakeRecording = FakeRecording()
    registry: ClockRegistry = ClockRegistry()
    registry.set_sync("phone", ClockSync(offset_ns=1_000_000, uncertainty_ns=2_000_000))
    logger: VideoLogger = VideoLogger(
        recording=recording,
        stream=FakeBinaryStream(),
        _lock=Lock(),
        application_id="iphone-rerun-test",
        _recording_id="fake-recording",
        clock_registry=registry,
    )
    sample: PoseSampleEvent = replace(pose_event(), node_id="phone")

    logger.log_pose(sample)
    logger.log_pose(replace(sample, sequence=2, capture_id=2))
    registry.set_sync("phone", ClockSync(offset_ns=3_000_000, uncertainty_ns=4_000_000))
    logger.log_pose(replace(sample, sequence=3, capture_id=3))

    sync_paths: list[str] = [path for path, _archetype, _static in recording.logs if "/sync/" in path]
    assert sync_paths == [
        "world/rig_00/sync/offset_ms",
        "world/rig_00/sync/uncertainty_ms",
        "world/rig_00/sync/offset_ms",
        "world/rig_00/sync/uncertainty_ms",
    ]


def test_clock_mapping_cache_refreshes_only_when_registry_generation_changes() -> None:
    """Stable mappings avoid registry locks while updates refresh the cache."""

    class CountingClockRegistry(ClockRegistry):
        sync_calls: int = 0

        def sync(self, node_id: str) -> ClockSync | None:
            """Count mapping reads delegated to the lock-owning registry."""
            self.sync_calls += 1
            return super().sync(node_id)

    recording: FakeRecording = FakeRecording()
    registry: CountingClockRegistry = CountingClockRegistry()
    registry.set_sync("phone", ClockSync(offset_ns=1_000_000, uncertainty_ns=2_000_000))
    logger: VideoLogger = VideoLogger(
        recording=recording,
        stream=FakeBinaryStream(),
        _lock=Lock(),
        application_id="iphone-rerun-test",
        _recording_id="fake-recording",
        clock_registry=registry,
    )
    sample: PoseSampleEvent = replace(pose_event(), node_id="phone")

    logger.log_pose(sample)
    logger.log_pose(replace(sample, sequence=2, capture_id=2))
    registry.set_sync("phone", ClockSync(offset_ns=3_000_000, uncertainty_ns=4_000_000))
    logger.log_pose(replace(sample, sequence=3, capture_id=3))

    assert registry.sync_calls == 2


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


def test_composed_blueprint_deduplicates_node_set_and_replays_once() -> None:
    """Membership and mode changes resend; samples and replay never fan out per node."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=2, duration_seconds=1.0
    )
    phone_a: VideoSampleEvent = replace(
        event(samples[0], epoch=1, timestamp_ns=1_000_000_000), node_id="phone-a"
    )
    phone_b: VideoSampleEvent = replace(
        event(samples[1], epoch=1, timestamp_ns=2_000_000_000), node_id="phone-b"
    )

    logger.log_video(phone_a, camera=CameraMode.ARKIT)
    logger.log_video(phone_b, camera=CameraMode.DUAL)
    logger.log_video(replace(phone_a, sequence=2, capture_id=2), camera=CameraMode.ARKIT)
    assert len(recording.blueprints) == 2

    logger.log_video(replace(phone_b, sequence=2, capture_id=2), camera=CameraMode.ULTRAWIDE)
    assert len(recording.blueprints) == 3

    logger.replay_static_state()
    assert len(recording.blueprints) == 4
