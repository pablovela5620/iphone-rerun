"""Motion attitude, gravity, and replay Rerun mapping tests."""

from dataclasses import replace
import json
import math
from pathlib import Path
from typing import Any, cast

from beartype.roar import BeartypeCallHintParamViolation
import pytest
import rerun as rr

from iphone_rerun.rerun_stream import (
    C_DEVICE_FROM_RIG_XYZW,
    DisposableEventQueue,
    LoggingEnvelope,
    VideoLogger,
    _mode_application_id,
    _motion_rig_quaternion,
)
from iphone_rerun.camera_geometry import BlueprintLayout
from iphone_rerun.dual_logging import DepthMapSnapshot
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
    DUAL_CAMERA,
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


def rotate_vector(
    quaternion_xyzw: tuple[float, float, float, float],
    vector_xyz: tuple[float, float, float],
) -> tuple[float, float, float]:
    """Rotate a vector by an xyzw quaternion."""
    x: float
    y: float
    z: float
    w: float
    x, y, z, w = quaternion_xyzw
    vx: float
    vy: float
    vz: float
    vx, vy, vz = vector_xyz
    tx: float = 2.0 * (y * vz - z * vy)
    ty: float = 2.0 * (z * vx - x * vz)
    tz: float = 2.0 * (x * vy - y * vx)
    return (
        vx + w * tx + y * tz - z * ty,
        vy + w * ty + z * tx - x * tz,
        vz + w * tz + x * ty - y * tx,
    )


@pytest.mark.parametrize(
    ("attitude_xyzw", "gravity_device_xyz", "expected_gravity_rig_xyz"),
    [
        # Flat, screen up: device gravity and rig gravity are both -Z.
        ((0.0, 0.0, 0.0, 1.0), (0.0, 0.0, -1.0), (0.0, 0.0, -1.0)),
        # Portrait upright reports reference_from_device = Rx(+90 degrees).
        ((2**-0.5, 0.0, 0.0, 2**-0.5), (0.0, -1.0, 0.0), (1.0, 0.0, 0.0)),
    ],
)
def test_motion_attitude_maps_device_gravity_through_rig_to_world_down(
    attitude_xyzw: tuple[float, float, float, float],
    gravity_device_xyz: tuple[float, float, float],
    expected_gravity_rig_xyz: tuple[float, float, float],
) -> None:
    """CoreMotion attitude maps physically measured gravity to world -Y."""
    device_from_rig_xyzw: tuple[float, float, float, float] = C_DEVICE_FROM_RIG_XYZW
    rig_from_device_xyzw: tuple[float, float, float, float] = (
        -device_from_rig_xyzw[0], -device_from_rig_xyzw[1],
        -device_from_rig_xyzw[2], device_from_rig_xyzw[3],
    )
    gravity_rig_xyz: tuple[float, float, float] = rotate_vector(
        rig_from_device_xyzw, gravity_device_xyz
    )
    assert gravity_rig_xyz == pytest.approx(expected_gravity_rig_xyz)
    assert rotate_vector(_motion_rig_quaternion(attitude_xyzw), gravity_rig_xyz) == pytest.approx(
        (0.0, -1.0, 0.0), abs=1e-12
    )


def test_motion_attitude_probe_maps_measured_gravity_to_world_down() -> None:
    """Bench-phone attitude and acceleration agree within three degrees."""
    fixture: Path = Path("tests/fixtures/attitude_gravity_probe.jsonl")
    records: list[dict[str, object]] = [json.loads(line) for line in fixture.read_text().splitlines()]
    poses: list[tuple[float, float, float, float]] = [tuple(record["q"]) for record in records if record["kind"] == "pose"]  # type: ignore[arg-type]
    accelerations: list[tuple[float, float, float]] = [tuple(record["a"]) for record in records if record["kind"] == "imu"]  # type: ignore[arg-type]
    mean_device_xyz: tuple[float, float, float] = tuple(
        sum(sample[axis] for sample in accelerations) / len(accelerations) for axis in range(3)
    )  # type: ignore[assignment]
    c: tuple[float, float, float, float] = C_DEVICE_FROM_RIG_XYZW
    gravity_rig_xyz: tuple[float, float, float] = rotate_vector((-c[0], -c[1], -c[2], c[3]), mean_device_xyz)
    world_directions: list[tuple[float, float, float]] = [
        rotate_vector(_motion_rig_quaternion(pose), gravity_rig_xyz) for pose in poses
    ]
    mean_world_xyz: tuple[float, float, float] = tuple(
        sum(direction[axis] for direction in world_directions) / len(world_directions) for axis in range(3)
    )  # type: ignore[assignment]
    norm: float = math.sqrt(sum(value * value for value in mean_world_xyz))
    angle_degrees: float = math.degrees(math.acos(max(-1.0, min(1.0, -mean_world_xyz[1] / norm))))
    assert angle_degrees < 3.0


@pytest.mark.parametrize("attitude_xyzw", [(0.0, 0.0, 0.0, 0.0), (math.nan, 0.0, 0.0, 1.0), (math.inf, 0.0, 0.0, 1.0)])
def test_motion_attitude_rejects_invalid_quaternion(
    attitude_xyzw: tuple[float, float, float, float],
) -> None:
    """Invalid motion attitudes never reach the displayed rig."""
    with pytest.raises(ValueError):
        _motion_rig_quaternion(attitude_xyzw)


def test_motion_pose_logs_rotation_only_coordinates_once_and_replays() -> None:
    """Dual attitude poses the rig without claiming translation or trajectory."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    sample: MotionAttitudeEvent = MotionAttitudeEvent(
        node_id="phone", stream_id=POSE_MOTION, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1_000_000_000,
        clock_domain_id="mach_absolute", receive_monotonic=1.0,
        admission_camera=DUAL_CAMERA, control_generation=1,
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
    )

    logger.log_pose(sample)
    logger.log_pose(replace(sample, sequence=2, source_timestamp_ns=2_000_000_000))
    logger.log_pose(
        replace(
            sample,
            node_id="tablet",
            sequence=1,
            source_timestamp_ns=1_000_000_000,
        )
    )

    coordinate_logs: list[tuple[str, Any, bool]] = [
        log for log in recording.logs
        if type(log[1]) is type(rr.ViewCoordinates.RIGHT_HAND_Y_UP)
    ]
    transforms: list[rr.Transform3D] = [
        archetype for path, archetype, _static in recording.logs
        if path == "video/phone" and isinstance(archetype, rr.Transform3D)
    ]
    assert len(coordinate_logs) == 1
    assert coordinate_logs[0][0] == "video"
    assert coordinate_logs[0][2] is True
    assert len(transforms) == 2
    assert transforms[-1].translation is None
    assert not any(isinstance(log[1], rr.LineStrips3D) for log in recording.logs)

    recording.logs.clear()
    logger.replay_static_state()
    replay_paths: list[str] = [path for path, _archetype, _static in recording.logs]
    assert replay_paths == ["video", "video/phone", "video/tablet"]


def test_motion_replay_is_cleared_and_rebuilt_across_same_epoch_mode_changes() -> None:
    """Dual attitude replay never survives a fallback mode transition."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    motion: MotionAttitudeEvent = MotionAttitudeEvent(
        node_id="synthetic-cam", stream_id=POSE_MOTION, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1_000_000_000,
        clock_domain_id="mach_absolute", receive_monotonic=1.0,
        admission_camera=DUAL_CAMERA, control_generation=1,
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
    )
    encoded: list[SyntheticSample] = generate_test_h264_samples()
    fallback_video: VideoSampleEvent = event(encoded[0], epoch=1, timestamp_ns=2_000_000_000)

    logger.log_pose(motion)
    assert "synthetic-cam" in logger._dual.motion_replay_by_node
    logger.log_video(fallback_video, camera=CameraMode.ULTRAWIDE)
    assert "synthetic-cam" not in logger._dual.motion_replay_by_node

    logger.log_pose(replace(
        motion,
        sequence=2,
        capture_id=2,
        source_timestamp_ns=3_000_000_000,
        quaternion_xyzw=(0.0, 0.0, 2**-0.5, 2**-0.5),
    ))
    rebuilt: tuple[float, float, float, float] = logger._dual.motion_replay_by_node[
        "synthetic-cam"
    ].quaternion_xyzw
    assert rebuilt == pytest.approx(_motion_rig_quaternion((0.0, 0.0, 2**-0.5, 2**-0.5)))
