"""Decode authoritative protobuf MCAP messages into coordinator domain events."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

from google.protobuf.message import DecodeError, Message
from mcap.reader import make_reader

from iphone_rerun.samples import (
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
    POSE_ARKIT,
    VIDEO_ULTRAWIDE,
)
from iphone_rerun.v1 import depth_pb2, imu_pb2, pose_pb2, video_pb2

MasterEvent: TypeAlias = (
    VideoSampleEvent | PoseSampleEvent | ImuSampleEvent | DepthSampleEvent | ConfidenceSampleEvent
)


@dataclass(frozen=True, slots=True)
class DecodedRecord:
    """One supported MCAP record or an attributable protobuf corruption."""

    event: MasterEvent | None
    """Decoded domain event, or None for malformed protobuf bytes."""
    corrupt_stream_id: str | None
    """Expected stream for malformed bytes, or None for a decoded event."""


MESSAGE_CLASSES: dict[str, type[Message]] = {
    video_pb2.VideoSample.DESCRIPTOR.full_name: video_pb2.VideoSample,
    pose_pb2.PoseSample.DESCRIPTOR.full_name: pose_pb2.PoseSample,
    imu_pb2.ImuSample.DESCRIPTOR.full_name: imu_pb2.ImuSample,
    depth_pb2.DepthSample.DESCRIPTOR.full_name: depth_pb2.DepthSample,
    depth_pb2.ConfidenceSample.DESCRIPTOR.full_name: depth_pb2.ConfidenceSample,
}
"""Supported master payload bindings by protobuf full name."""

STREAM_IDS: dict[str, str] = {
    video_pb2.VideoSample.DESCRIPTOR.full_name: VIDEO_ULTRAWIDE,
    pose_pb2.PoseSample.DESCRIPTOR.full_name: POSE_ARKIT,
    imu_pb2.ImuSample.DESCRIPTOR.full_name: IMU_MOTION,
    depth_pb2.DepthSample.DESCRIPTOR.full_name: DEPTH_ARKIT,
    depth_pb2.ConfidenceSample.DESCRIPTOR.full_name: CONFIDENCE_ARKIT,
}
"""Stream attribution for corrupt payloads by protobuf full name."""


def _generated_message(message: Message) -> Message | None:
    """Return this package's binding for a supported message, reparsing only foreign types."""
    message_class: type[Message] | None = MESSAGE_CLASSES.get(message.DESCRIPTOR.full_name)
    if message_class is None:
        return None
    if isinstance(message, message_class):
        return message
    generated: Message = message_class()
    generated.ParseFromString(message.SerializeToString())
    return generated


def domain_event(message: Message) -> MasterEvent | None:
    """Map one supported protobuf payload through the live domain boundary."""
    generated: Message | None = _generated_message(message)
    if generated is None:
        return None
    identity = generated.identity
    common: dict[str, object] = {
        "node_id": identity.node_id,
        "stream_id": identity.stream_id,
        "session_id": identity.session_id,
        "stream_epoch": identity.stream_epoch,
        "sequence": identity.sequence,
        "capture_id": identity.capture_id,
        "source_timestamp_ns": identity.source_timestamp_ns,
        "clock_domain_id": identity.clock_domain_id,
        "receive_monotonic": 0.0,
    }
    if isinstance(generated, video_pb2.VideoSample):
        return VideoSampleEvent(
            **common,
            keyframe=generated.keyframe,
            codec_config_id=generated.codec_config_id,
            payload=generated.payload,
            send_timestamp_ns=generated.send_timestamp_ns,
        )
    if isinstance(generated, pose_pb2.PoseSample):
        return PoseSampleEvent(
            **common,
            translation=(generated.pose.translation_x, generated.pose.translation_y, generated.pose.translation_z),
            quaternion_xyzw=(
                generated.pose.quaternion_x, generated.pose.quaternion_y,
                generated.pose.quaternion_z, generated.pose.quaternion_w,
            ),
            intrinsics_fx_fy_cx_cy=(
                generated.intrinsics.fx, generated.intrinsics.fy,
                generated.intrinsics.cx, generated.intrinsics.cy,
            ),
            resolution_wh=(generated.intrinsics.width, generated.intrinsics.height),
        )
    if isinstance(generated, imu_pb2.ImuSample):
        return ImuSampleEvent(
            **common,
            acceleration_xyz=(generated.accel_x, generated.accel_y, generated.accel_z),
            angular_velocity_xyz=(generated.gyro_x, generated.gyro_y, generated.gyro_z),
        )
    if isinstance(generated, depth_pb2.DepthSample):
        return DepthSampleEvent(
            **common, width=generated.width, height=generated.height,
            row_stride_bytes=generated.row_stride_bytes, unit_scale=generated.unit_scale,
            invalid_value=generated.invalid_value, data=generated.data,
        )
    if isinstance(generated, depth_pb2.ConfidenceSample):
        return ConfidenceSampleEvent(
            **common, width=generated.width, height=generated.height,
            row_stride_bytes=generated.row_stride_bytes, data=generated.data,
        )
    return None


def iter_segment_records(
    path: Path,
    *,
    only: frozenset[str] | None = None,
) -> Iterator[DecodedRecord]:
    """Yield supported events and attributable malformed protobuf records.

    Args:
        path: MCAP segment to decode.
        only: When given, protobuf full names to decode; other payloads are
            skipped before parsing (video payload copies dominate the cost).
    """
    with path.open("rb") as source:
        for schema, _channel, message in make_reader(source).iter_messages(log_time_order=True):
            if schema is None or (only is not None and schema.name not in only):
                continue
            message_class: type[Message] | None = MESSAGE_CLASSES.get(schema.name)
            if message_class is None:
                continue
            protobuf: Message = message_class()
            try:
                protobuf.ParseFromString(message.data)
            except DecodeError:
                yield DecodedRecord(event=None, corrupt_stream_id=STREAM_IDS[schema.name])
                continue
            event: MasterEvent | None = domain_event(protobuf)
            if event is not None:
                yield DecodedRecord(event=event, corrupt_stream_id=None)


def iter_segment_events(
    path: Path,
    *,
    only: frozenset[str] | None = None,
) -> Iterator[MasterEvent]:
    """Yield valid supported domain events from one MCAP segment."""
    for record in iter_segment_records(path, only=only):
        if record.event is not None:
            yield record.event


def accepted_segment_paths(root: Path, recording_id: str) -> list[Path]:
    """Return accepted immutable segments in deterministic segment order."""
    paths: list[Path] = list((root / "accepted" / recording_id).glob("*.mcap"))
    matches: list[re.Match[str] | None] = [
        re.fullmatch(r"segment-(\d+)\.mcap", path.name) for path in paths
    ]
    if all(match is not None for match in matches):
        return [
            path for _index, path in sorted(
                (int(match.group(1)), path)
                for path, match in zip(paths, matches, strict=True)
                if match is not None
            )
        ]
    return sorted(paths)
