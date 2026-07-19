"""Behavioral tests for authoritative MCAP replay."""

import random
from pathlib import Path
from typing import Any

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import Message
from mcap_protobuf.writer import Writer
import pytest

from iphone_rerun.mcap_events import (
    MasterEvent,
    accepted_segment_paths,
    iter_segment_events,
    sorted_segment_paths,
)
from iphone_rerun.replay import replay_recording
from iphone_rerun.samples import (
    ArkitPoseEvent,
    ConfidenceSampleEvent,
    CalibrationEvent,
    DepthSampleEvent,
    MotionAttitudeEvent,
    VideoSampleEvent,
)
from iphone_rerun.streams import CameraMode, POSE_ARKIT, POSE_MOTION
from iphone_rerun.v1 import calibration_pb2, common_pb2, depth_pb2, imu_pb2, pose_pb2, video_pb2


from support import FakeVideoLogger, calibration_report


class CountingLogger(FakeVideoLogger):
    """Minimal public VideoLogger mapping stub."""


def _old_message_classes() -> dict[str, type[Message]]:
    """Build the pre-oneof pose and repeated-float calibration bindings."""
    descriptor_set: descriptor_pb2.FileDescriptorSet = descriptor_pb2.FileDescriptorSet.FromString(
        (Path(pose_pb2.__file__).parent / "descriptor_set.binpb").read_bytes()
    )
    pose_file: descriptor_pb2.FileDescriptorProto = next(
        file for file in descriptor_set.file
        if file.name == "iphone_rerun/v1/pose.proto"
    )
    pose_sample: descriptor_pb2.DescriptorProto = next(
        message for message in pose_file.message_type if message.name == "PoseSample"
    )
    world_pose: descriptor_pb2.DescriptorProto = next(
        message for message in pose_file.message_type if message.name == "WorldPose"
    )
    camera_pose: descriptor_pb2.DescriptorProto = pose_file.message_type.add()
    camera_pose.CopyFrom(world_pose)
    camera_pose.name = "CameraPose"
    del camera_pose.field[7:]
    identity_field: descriptor_pb2.FieldDescriptorProto = descriptor_pb2.FieldDescriptorProto()
    identity_field.CopyFrom(next(field for field in pose_sample.field if field.name == "identity"))
    pose_sample.ClearField("field")
    pose_sample.ClearField("oneof_decl")
    pose_sample.ClearField("reserved_range")
    pose_sample.ClearField("reserved_name")
    pose_sample.field.add().CopyFrom(identity_field)
    old_pose = pose_sample.field.add(
        name="pose",
        number=2,
        label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".iphone_rerun.v1.CameraPose",
    )
    assert old_pose.number == 2
    pose_sample.field.add(
        name="intrinsics",
        number=3,
        label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".iphone_rerun.v1.CameraIntrinsics",
    )

    calibration_file: descriptor_pb2.FileDescriptorProto = next(
        file for file in descriptor_set.file
        if file.name == "iphone_rerun/v1/calibration.proto"
    )
    camera: descriptor_pb2.DescriptorProto = next(
        message for message in calibration_file.message_type
        if message.name == "CameraCalibration"
    )
    camera.ClearField("reserved_range")
    parent_from_camera: descriptor_pb2.FieldDescriptorProto = next(
        field for field in camera.field if field.name == "parent_from_camera"
    )
    parent_from_camera.number = 4
    parent_from_camera.label = descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED
    parent_from_camera.type = descriptor_pb2.FieldDescriptorProto.TYPE_FLOAT
    parent_from_camera.ClearField("type_name")

    pool: descriptor_pool.DescriptorPool = descriptor_pool.DescriptorPool()
    for file in descriptor_set.file:
        pool.AddSerializedFile(file.SerializeToString())
    names: tuple[str, ...] = (
        "iphone_rerun.v1.SampleIdentity",
        "iphone_rerun.v1.PoseSample",
        "iphone_rerun.v1.CalibrationReport",
    )
    return {
        name: message_factory.GetMessageClass(pool.FindMessageTypeByName(name))
        for name in names
    }


def _set_old_identity(message: Message, stream_id: str, sequence: int) -> None:
    """Populate the shared identity on one dynamically bound old message."""
    identity: Any = message.identity
    identity.node_id = "phone"
    identity.stream_id = stream_id
    identity.session_id = "session"
    identity.stream_epoch = 1
    identity.sequence = sequence
    identity.capture_id = sequence
    identity.source_timestamp_ns = sequence
    identity.clock_domain_id = "clock"


def _identity(
    stream: str,
    sequence: int,
    *,
    epoch: int = 1,
    session: str = "session",
) -> common_pb2.SampleIdentity:
    return common_pb2.SampleIdentity(
        node_id="phone", stream_id=stream, session_id=session, stream_epoch=epoch,
        sequence=sequence, capture_id=sequence, source_timestamp_ns=sequence,
        clock_domain_id="clock",
    )


def test_replay_maps_synthetic_depth_and_confidence_through_video_logger(tmp_path: Path) -> None:
    """Every supported master payload is fed once through the existing logger API."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    with (accepted / "segment-000001.mcap").open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message("/video", video_pb2.VideoSample(
            identity=_identity("video/ultrawide", 1), keyframe=True, payload=b"frame",
        ), log_time=1)
        writer.write_message("/imu", imu_pb2.ImuSample(
            identity=_identity("imu/motion", 2), accel_x=1.0,
        ), log_time=2)
        writer.write_message("/depth", depth_pb2.DepthSample(
            identity=_identity("depth/arkit", 3), width=1, height=1,
            row_stride_bytes=2, unit_scale=0.001, data=b"\x01\x00",
        ), log_time=3)
        writer.write_message("/confidence", depth_pb2.ConfidenceSample(
            identity=_identity("confidence/arkit", 4), width=1, height=1,
            row_stride_bytes=1, data=b"\x02",
        ), log_time=4)
        writer.finish()
    logger: CountingLogger = CountingLogger()

    count: int = replay_recording(tmp_path, "recording", tmp_path / "derived.rrd", logger=logger)

    assert count == 4
    assert len(logger.events) == 4
    assert isinstance(logger.events[2][0], DepthSampleEvent)
    assert isinstance(logger.events[3][0], ConfidenceSampleEvent)

    output: Path = tmp_path / "derived.rrd"
    assert replay_recording(tmp_path, "recording", output) == 4
    assert output.is_file()
    assert output.stat().st_size > 0


def test_mcap_calibration_channel_decodes_and_replays_rig(tmp_path: Path) -> None:
    """CameraCalibration master records become domain events and reach replay."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    segment: Path = accepted / "segment-000001.mcap"
    transform: tuple[float, ...] = (
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        -0.014, 0.0, 0.0, 1.0,
    )
    with segment.open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message(
            "calibration/ultrawide",
            calibration_report(
                node_id="phone",
                parent_from_camera=transform,
            ),
            log_time=1,
        )
        writer.write_message("video/ultrawide", video_pb2.VideoSample(
            identity=_identity("video/ultrawide", 1), keyframe=True, payload=b"frame",
        ), log_time=2)
        writer.finish()

    events = list(iter_segment_events(segment))
    calibration: CalibrationEvent = events[0]
    assert isinstance(calibration, CalibrationEvent)
    assert calibration.stream_id == "video/ultrawide"
    assert calibration.parent_stream_id == "video/wide"
    assert calibration.calibration_id == 7
    logger: CountingLogger = CountingLogger()

    assert replay_recording(tmp_path, "recording", tmp_path / "derived.rrd", logger=logger) == 2
    replayed: CalibrationEvent = logger.events[0]
    assert isinstance(replayed, CalibrationEvent)
    assert replayed.node_id == "phone"
    assert replayed.stream_epoch == 1
    assert logger.events[1][1] == "rear-ultra-wide"


def test_old_embedded_schema_replays_pose_attitude_and_calibration(tmp_path: Path) -> None:
    """Historical masters decode through their writing-time field layouts."""
    classes: dict[str, type[Message]] = _old_message_classes()
    old_pose_class: type[Message] = classes["iphone_rerun.v1.PoseSample"]
    arkit: Any = old_pose_class()
    _set_old_identity(arkit, POSE_ARKIT, 1)
    arkit.pose.translation_x = 1.0
    arkit.pose.translation_y = 2.0
    arkit.pose.translation_z = 3.0
    arkit.pose.quaternion_y = 2**-0.5
    arkit.pose.quaternion_w = 2**-0.5
    arkit.intrinsics.fx = 1500.0
    arkit.intrinsics.fy = 1490.0
    arkit.intrinsics.cx = 960.0
    arkit.intrinsics.cy = 540.0
    arkit.intrinsics.width = 1920
    arkit.intrinsics.height = 1080

    motion: Any = old_pose_class()
    _set_old_identity(motion, POSE_MOTION, 2)
    motion.pose.quaternion_x = 0.125
    motion.pose.quaternion_y = -0.25
    motion.pose.quaternion_z = 0.5
    motion.pose.quaternion_w = 0.75

    old_report_class: type[Message] = classes["iphone_rerun.v1.CalibrationReport"]
    report: Any = old_report_class()
    report.node_id = "phone"
    report.session_id = "session"
    report.stream_epoch = 1
    camera: Any = report.cameras.add()
    camera.stream_id = "video/ultrawide"
    camera.intrinsics.fx = 494.3
    camera.intrinsics.fy = 494.0
    camera.intrinsics.cx = 640.0
    camera.intrinsics.cy = 360.0
    camera.intrinsics.width = 1280
    camera.intrinsics.height = 720
    camera.parent_stream_id = "video/wide"
    transform: tuple[float, ...] = (
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        -0.014, 0.0, 0.0, 1.0,
    )
    camera.parent_from_camera.extend(transform)
    camera.calibration_id = 7

    current_pose: pose_pb2.PoseSample = pose_pb2.PoseSample.FromString(arkit.SerializeToString())
    current_report: calibration_pb2.CalibrationReport = calibration_pb2.CalibrationReport.FromString(
        report.SerializeToString()
    )
    assert current_pose.WhichOneof("pose") is None
    assert not current_report.cameras[0].HasField("parent_from_camera")

    segment: Path = tmp_path / "old-schema.mcap"
    with segment.open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message(POSE_ARKIT, arkit, log_time=1)
        writer.write_message(POSE_MOTION, motion, log_time=2)
        writer.write_message("calibration/ultrawide", report, log_time=3)
        writer.finish()

    events: list[MasterEvent] = list(iter_segment_events(segment))
    assert len(events) == 3
    assert isinstance(events[0], ArkitPoseEvent)
    assert events[0].translation == (1.0, 2.0, 3.0)
    assert events[0].intrinsics_fx_fy_cx_cy == (1500.0, 1490.0, 960.0, 540.0)
    assert events[0].resolution_wh == (1920, 1080)
    assert isinstance(events[1], MotionAttitudeEvent)
    assert events[1].quaternion_xyzw == (0.125, -0.25, 0.5, 0.75)
    assert isinstance(events[2], CalibrationEvent)
    assert events[2].parent_from_camera == pytest.approx(transform)


def test_mcap_replay_skips_semantically_invalid_v5_contracts(tmp_path: Path) -> None:
    """Replay applies the same oneof and Mat4 shape boundary as live ingest."""
    segment: Path = tmp_path / "invalid-contracts.mcap"
    with segment.open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message(
            "pose/arkit",
            pose_pb2.PoseSample(identity=_identity("pose/arkit", 1)),
            log_time=1,
        )
        writer.write_message(
            "calibration/ultrawide",
            calibration_report(
                node_id="phone",
                parent_from_camera=calibration_pb2.Mat4(values=[0.0] * 15),
            ),
            log_time=2,
        )
        writer.finish()

    assert list(iter_segment_events(segment)) == []


def test_replay_writes_master_data_to_the_output_rrd(tmp_path: Path) -> None:
    """The derived RRD holds the replayed payloads, not just stream headers."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    # Deterministic but incompressible: the RRD stream is compressed, so a
    # repeating pattern would shrink to nothing and mask a dropped payload.
    payload: bytes = random.Random(0).randbytes(200_000)
    with (accepted / "segment-000001.mcap").open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message("/video", video_pb2.VideoSample(
            identity=_identity("video/ultrawide", 1), keyframe=True, payload=payload,
        ), log_time=1)
        writer.finish()

    output_rrd: Path = tmp_path / "derived.rrd"
    count: int = replay_recording(tmp_path, "recording", output_rrd)
    assert count == 1
    assert output_rrd.stat().st_size > len(payload) // 2


def test_replay_routes_both_dual_video_streams_to_dual_mode(tmp_path: Path) -> None:
    """Wide and ultrawide master channels preserve their ids under one dual layout."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    with (accepted / "segment-000001.mcap").open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message("video/wide", video_pb2.VideoSample(
            identity=_identity("video/wide", 1), keyframe=True, payload=b"wide",
        ), log_time=1)
        writer.write_message("video/ultrawide", video_pb2.VideoSample(
            identity=_identity("video/ultrawide", 2), keyframe=True, payload=b"ultrawide",
        ), log_time=2)
        writer.finish()
    logger: CountingLogger = CountingLogger()

    assert replay_recording(tmp_path, "recording", tmp_path / "derived.rrd", logger=logger) == 2
    routed = [(event.stream_id, camera) for event, camera in logger.events]
    assert routed == [
        ("video/wide", "rear-dual"),
        ("video/ultrawide", "rear-dual"),
    ]


def test_replay_classifies_camera_mode_per_session_epoch(tmp_path: Path) -> None:
    """Topics from different epochs cannot synthesize a dual-camera epoch."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    with (accepted / "segment-000001.mcap").open("wb") as output:
        writer: Writer = Writer(output, compression=None)
        writer.write_message("video/wide", video_pb2.VideoSample(
            identity=_identity("video/wide", 1, epoch=1), keyframe=True, payload=b"wide",
        ), log_time=1)
        writer.write_message("pose/arkit", pose_pb2.PoseSample(
            identity=_identity("pose/arkit", 1, epoch=1),
            world=pose_pb2.WorldPose(
                quaternion_w=1.0,
                intrinsics=pose_pb2.CameraIntrinsics(
                    fx=1.0, fy=1.0, width=1, height=1
                ),
            ),
        ), log_time=2)
        writer.write_message("video/ultrawide", video_pb2.VideoSample(
            identity=_identity("video/ultrawide", 1, epoch=2), keyframe=True, payload=b"ultra",
        ), log_time=3)
        writer.finish()
    logger: CountingLogger = CountingLogger()

    replay_recording(tmp_path, "recording", tmp_path / "derived.rrd", logger=logger)

    routed = [
        (item[0].stream_epoch, item[1])
        for item in logger.events
        if isinstance(item, tuple) and isinstance(item[0], VideoSampleEvent)
    ]
    assert routed == [(1, "arkit-rgb"), (2, "rear-ultra-wide")]


def test_accepted_segments_sort_by_numeric_suffix_with_lexical_fallback(tmp_path: Path) -> None:
    """Swift segment indexes retain numeric order across width expansion."""
    accepted: Path = tmp_path / "accepted" / "recording"
    accepted.mkdir(parents=True)
    for name in ("segment-1000000.mcap", "segment-999999.mcap"):
        (accepted / name).touch()
    assert [path.name for path in accepted_segment_paths(tmp_path, "recording")] == [
        "segment-999999.mcap", "segment-1000000.mcap",
    ]

    (accepted / "custom.mcap").touch()
    assert [path.name for path in accepted_segment_paths(tmp_path, "recording")] == [
        "custom.mcap", "segment-1000000.mcap", "segment-999999.mcap",
    ]
    assert [path.name for path in sorted_segment_paths(accepted)] == [
        "custom.mcap", "segment-1000000.mcap", "segment-999999.mcap",
    ]
