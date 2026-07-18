"""Decode authoritative protobuf MCAP messages into coordinator domain events."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

from google.protobuf.message import DecodeError, Message
from mcap.reader import make_reader
from mcap.summary import Summary

from iphone_rerun.sample_validation import (
    _validate_pose_sample,
    validate_camera_calibration,
)
from iphone_rerun.samples import (
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
    pose_event_from_proto,
)
from iphone_rerun.v1 import calibration_pb2, depth_pb2, imu_pb2, pose_pb2, video_pb2

MasterEvent: TypeAlias = (
    VideoSampleEvent
    | PoseSampleEvent
    | ImuSampleEvent
    | DepthSampleEvent
    | ConfidenceSampleEvent
    | CalibrationEvent
)


@dataclass(frozen=True, slots=True)
class DecodedRecord:
    """One supported MCAP record or an attributable protobuf corruption."""

    event: MasterEvent | None
    """Decoded domain event, or None for malformed protobuf bytes."""
    corrupt_stream_id: str | None
    """Expected stream for malformed bytes, or None for a decoded event."""
    master_stream_id: str
    """Authoritative MCAP channel topic carrying this record."""


MESSAGE_CLASSES: dict[str, type[Message]] = {
    video_pb2.VideoSample.DESCRIPTOR.full_name: video_pb2.VideoSample,
    pose_pb2.PoseSample.DESCRIPTOR.full_name: pose_pb2.PoseSample,
    imu_pb2.ImuSample.DESCRIPTOR.full_name: imu_pb2.ImuSample,
    depth_pb2.DepthSample.DESCRIPTOR.full_name: depth_pb2.DepthSample,
    depth_pb2.ConfidenceSample.DESCRIPTOR.full_name: depth_pb2.ConfidenceSample,
    calibration_pb2.CameraCalibration.DESCRIPTOR.full_name: calibration_pb2.CameraCalibration,
    calibration_pb2.CalibrationReport.DESCRIPTOR.full_name: calibration_pb2.CalibrationReport,
}
"""Supported master payload bindings by protobuf full name."""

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
    if isinstance(generated, calibration_pb2.CameraCalibration):
        if validate_camera_calibration(generated) is not None:
            return None
        return CalibrationEvent.from_camera_proto(generated)
    if isinstance(generated, calibration_pb2.CalibrationReport):
        if not generated.cameras:
            return None
        if validate_camera_calibration(generated.cameras[0]) is not None:
            return None
        return CalibrationEvent.from_camera_proto(
            generated.cameras[0],
            node_id=generated.node_id,
            session_id=generated.session_id,
            stream_epoch=generated.stream_epoch,
        )
    if isinstance(generated, video_pb2.VideoSample):
        return VideoSampleEvent.from_proto(generated)
    if isinstance(generated, pose_pb2.PoseSample):
        if _validate_pose_sample(generated) is not None:
            return None
        return pose_event_from_proto(generated)
    if isinstance(generated, imu_pb2.ImuSample):
        return ImuSampleEvent.from_proto(generated)
    if isinstance(generated, depth_pb2.DepthSample):
        return DepthSampleEvent.from_proto(generated)
    if isinstance(generated, depth_pb2.ConfidenceSample):
        return ConfidenceSampleEvent.from_proto(generated)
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
        for schema, channel, message in make_reader(source).iter_messages(log_time_order=True):
            if schema is None or (only is not None and schema.name not in only):
                continue
            message_class: type[Message] | None = MESSAGE_CLASSES.get(schema.name)
            if message_class is None:
                continue
            protobuf: Message = message_class()
            try:
                protobuf.ParseFromString(message.data)
            except DecodeError:
                # The recorder names each channel topic after the stream id,
                # which stays attributable even when the payload bytes do not
                # parse (and both video/wide and video/ultrawide share the
                # VideoSample schema, so the schema alone cannot say which).
                yield DecodedRecord(
                    event=None,
                    corrupt_stream_id=channel.topic,
                    master_stream_id=channel.topic,
                )
                continue
            event: MasterEvent | None = domain_event(protobuf)
            if event is not None:
                yield DecodedRecord(
                    event=event,
                    corrupt_stream_id=None,
                    master_stream_id=channel.topic,
                )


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


def segment_topics(path: Path) -> frozenset[str]:
    """Return channel topics from an MCAP summary without decoding payloads."""
    with path.open("rb") as source:
        summary: Summary | None = make_reader(source).get_summary()
    if summary is None:
        return frozenset()
    return frozenset(channel.topic for channel in summary.channels.values())
