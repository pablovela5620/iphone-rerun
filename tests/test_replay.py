"""Behavioral tests for authoritative MCAP replay."""

import random
from pathlib import Path
from typing import Any

from mcap_protobuf.writer import Writer

from iphone_rerun.mcap_events import accepted_segment_paths, iter_segment_events
from iphone_rerun.replay import replay_recording
from iphone_rerun.samples import (
    ArkitPoseEvent,
    ConfidenceSampleEvent,
    CalibrationEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.streams import CameraMode
from iphone_rerun.v1 import calibration_pb2, common_pb2, depth_pb2, imu_pb2, pose_pb2, video_pb2


class CountingLogger:
    """Minimal public VideoLogger mapping stub."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    def log_video(self, event: VideoSampleEvent, *, camera: CameraMode) -> None:
        self.events.append((event, camera))

    def log_pose(self, event: PoseSampleEvent) -> None:
        self.events.append(event)

    def log_imu(self, event: ImuSampleEvent) -> None:
        self.events.append(event)

    def log_arkit_depth(self, event: DepthSampleEvent, pose: ArkitPoseEvent | None) -> None:
        self.events.append((event, pose is not None))

    def log_lidar_depth(self, event: DepthSampleEvent) -> None:
        self.events.append((event, True))

    def log_confidence(self, event: ConfidenceSampleEvent, *, associated_with_depth: bool) -> None:
        self.events.append((event, associated_with_depth))

    def on_calibration(self, event: CalibrationEvent) -> None:
        self.events.append(event)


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
        writer.write_message("calibration/ultrawide", calibration_pb2.CalibrationReport(
            node_id="phone", session_id="session", stream_epoch=1,
            cameras=[calibration_pb2.CameraCalibration(
                stream_id="video/ultrawide",
                intrinsics=pose_pb2.CameraIntrinsics(
                    fx=494.3, fy=494.0, cx=640.0, cy=360.0, width=1280, height=720,
                ),
                parent_stream_id="video/wide",
                parent_from_camera=transform,
                calibration_id=7,
            )],
        ), log_time=1)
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
            pose=pose_pb2.CameraPose(quaternion_w=1.0),
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=1.0, fy=1.0, width=1, height=1,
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
