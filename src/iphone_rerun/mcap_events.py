"""Decode authoritative protobuf MCAP messages into coordinator domain events."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, TypeAlias

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError, Message
from mcap.reader import make_reader
from mcap.summary import Summary

from iphone_rerun.sample_validation import (
    validate_pose_sample,
    validate_camera_calibration,
)
from iphone_rerun.samples import (
    ArkitPoseEvent,
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    MotionAttitudeEvent,
    PoseSampleEvent,
    VideoSampleEvent,
    pose_event_from_proto,
)
from iphone_rerun.streams import POSE_MOTION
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

_SCHEMA_CLASSES: dict[tuple[str, bytes], type[Message]] = {}
"""Dynamic bindings cached by schema name and descriptor-set digest."""


def _message_descriptor_proto(
    descriptor_set: descriptor_pb2.FileDescriptorSet,
    full_name: str,
) -> descriptor_pb2.DescriptorProto | None:
    """Find one top-level message descriptor in an embedded descriptor set."""
    for file in descriptor_set.file:
        prefix: str = f"{file.package}." if file.package else ""
        if not full_name.startswith(prefix):
            continue
        message_name: str = full_name.removeprefix(prefix)
        if "." in message_name:
            continue
        for message in file.message_type:
            if message.name == message_name:
                return message
    return None


def _current_descriptor_proto(message_class: type[Message]) -> descriptor_pb2.DescriptorProto:
    """Return the generated class's message layout for fast-path comparison."""
    descriptor_proto = descriptor_pb2.DescriptorProto()
    message_class.DESCRIPTOR.CopyToProto(descriptor_proto)
    return descriptor_proto


def _dynamic_message_class(
    schema_name: str,
    schema_data: bytes,
) -> type[Message] | None:
    """Resolve a writing-time protobuf binding from one MCAP schema record."""
    current_class: type[Message] | None = MESSAGE_CLASSES.get(schema_name)
    if current_class is None:
        return None
    if not schema_data:
        return current_class
    digest: bytes = sha256(schema_data).digest()
    cache_key: tuple[str, bytes] = (schema_name, digest)
    cached: type[Message] | None = _SCHEMA_CLASSES.get(cache_key)
    if cached is not None:
        return cached
    descriptor_set = descriptor_pb2.FileDescriptorSet()
    try:
        descriptor_set.ParseFromString(schema_data)
    except DecodeError:
        return current_class
    embedded: descriptor_pb2.DescriptorProto | None = _message_descriptor_proto(
        descriptor_set,
        schema_name,
    )
    if embedded is None:
        return current_class
    if embedded == _current_descriptor_proto(current_class):
        _SCHEMA_CLASSES[cache_key] = current_class
        return current_class

    pool: Any = descriptor_pool.DescriptorPool()
    pending: list[descriptor_pb2.FileDescriptorProto] = list(descriptor_set.file)
    while pending:
        deferred: list[descriptor_pb2.FileDescriptorProto] = []
        for file in pending:
            try:
                pool.AddSerializedFile(file.SerializeToString())
            except TypeError:
                deferred.append(file)
        if len(deferred) == len(pending):
            return current_class
        pending = deferred
    try:
        descriptor: Any = pool.FindMessageTypeByName(schema_name)
    except KeyError:
        return current_class
    dynamic_class: type[Message] = message_factory.GetMessageClass(descriptor)
    _SCHEMA_CLASSES[cache_key] = dynamic_class
    return dynamic_class


def _old_pose_event(message: Message) -> ArkitPoseEvent | MotionAttitudeEvent:
    """Adapt one pre-oneof pose payload without applying new-schema validation."""
    sample: Any = message
    identity: Any = sample.identity
    common: dict[str, Any] = {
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
    quaternion_xyzw: tuple[float, float, float, float] = (
        sample.pose.quaternion_x,
        sample.pose.quaternion_y,
        sample.pose.quaternion_z,
        sample.pose.quaternion_w,
    )
    if identity.stream_id == POSE_MOTION:
        return MotionAttitudeEvent(
            **common,
            quaternion_xyzw=quaternion_xyzw,
        )
    return ArkitPoseEvent(
        **common,
        translation=(
            sample.pose.translation_x,
            sample.pose.translation_y,
            sample.pose.translation_z,
        ),
        quaternion_xyzw=quaternion_xyzw,
        intrinsics_fx_fy_cx_cy=(
            sample.intrinsics.fx,
            sample.intrinsics.fy,
            sample.intrinsics.cx,
            sample.intrinsics.cy,
        ),
        resolution_wh=(sample.intrinsics.width, sample.intrinsics.height),
    )


def _old_calibration_event(message: Message) -> CalibrationEvent | None:
    """Adapt pre-Mat4 calibration while retaining its tolerant matrix handling."""
    protobuf: Any = message
    if message.DESCRIPTOR.full_name == calibration_pb2.CalibrationReport.DESCRIPTOR.full_name:
        if not protobuf.cameras:
            return None
        camera: Any = protobuf.cameras[0]
        node_id: str = protobuf.node_id
        session_id: str = protobuf.session_id
        stream_epoch: int = protobuf.stream_epoch
    else:
        camera = protobuf
        node_id = ""
        session_id = ""
        stream_epoch = 0
    values: tuple[float, ...] = tuple(camera.parent_from_camera)
    parent_from_camera: tuple[float, ...] = values if len(values) == 16 else ()
    return CalibrationEvent(
        node_id=node_id,
        session_id=session_id,
        stream_epoch=stream_epoch,
        stream_id=camera.stream_id,
        intrinsics_fx_fy_cx_cy=(
            camera.intrinsics.fx,
            camera.intrinsics.fy,
            camera.intrinsics.cx,
            camera.intrinsics.cy,
        ),
        resolution_wh=(camera.intrinsics.width, camera.intrinsics.height),
        parent_stream_id=camera.parent_stream_id,
        parent_from_camera=parent_from_camera,
        calibration_id=camera.calibration_id,
    )


def _embedded_domain_event(message: Message) -> MasterEvent | None:
    """Adapt writing-time protobuf shapes into the current domain model."""
    full_name: str = message.DESCRIPTOR.full_name
    fields: set[str] = set(message.DESCRIPTOR.fields_by_name)
    if full_name == pose_pb2.PoseSample.DESCRIPTOR.full_name and "world" not in fields:
        return _old_pose_event(message)
    if full_name in {
        calibration_pb2.CameraCalibration.DESCRIPTOR.full_name,
        calibration_pb2.CalibrationReport.DESCRIPTOR.full_name,
    }:
        camera_descriptor: Any = (
            message.DESCRIPTOR.fields_by_name["cameras"].message_type
            if full_name == calibration_pb2.CalibrationReport.DESCRIPTOR.full_name
            else message.DESCRIPTOR
        )
        parent_descriptor = camera_descriptor.fields_by_name["parent_from_camera"]
        if parent_descriptor.type == parent_descriptor.TYPE_FLOAT:
            return _old_calibration_event(message)
    return domain_event(message)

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
        if validate_pose_sample(generated) is not None:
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
            message_class: type[Message] | None = _dynamic_message_class(
                schema.name,
                schema.data,
            )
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
            event: MasterEvent | None = _embedded_domain_event(protobuf)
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


def sorted_segment_paths(directory: Path) -> list[Path]:
    """Return one directory's MCAP files in deterministic segment order."""
    paths: list[Path] = list(directory.glob("*.mcap"))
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


def accepted_segment_paths(root: Path, recording_id: str) -> list[Path]:
    """Return accepted immutable segments in deterministic segment order."""
    return sorted_segment_paths(root / "accepted" / recording_id)


def segment_topics(path: Path) -> frozenset[str]:
    """Return channel topics from an MCAP summary without decoding payloads."""
    with path.open("rb") as source:
        summary: Summary | None = make_reader(source).get_summary()
    if summary is None:
        return frozenset()
    return frozenset(channel.topic for channel in summary.channels.values())
