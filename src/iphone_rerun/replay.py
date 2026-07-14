"""Derive a fresh Rerun recording from authoritative accepted MCAP."""

from pathlib import Path
from threading import Lock
from typing import Protocol, runtime_checkable
from uuid import uuid4

import rerun as rr

from iphone_rerun.mcap_events import MasterEvent, accepted_segment_paths, iter_segment_events
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.v1 import depth_pb2, pose_pb2
from iphone_rerun.samples import (
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)


class _NullBinarySink:
    """BinarySink stand-in for file replay; the file sink owns the bytes."""

    def read(self) -> bytes | None:
        """Return nothing: file replay never drains viewer chunks."""
        return None


@runtime_checkable
class ReplayLogger(Protocol):
    """Existing VideoLogger event mapping consumed by authoritative replay."""

    def log_video(self, event: VideoSampleEvent, *, camera: str) -> None: ...
    def log_pose(self, event: PoseSampleEvent) -> None: ...
    def log_imu(self, event: ImuSampleEvent) -> None: ...
    def log_depth(self, event: DepthSampleEvent, *, associated_with_pose: bool) -> None: ...
    def log_confidence(self, event: ConfidenceSampleEvent, *, associated_with_depth: bool) -> None: ...


def _capture_key(event: MasterEvent) -> tuple[str, int, int]:
    """Return the node/epoch/capture association identity used by live mapping."""
    return event.node_id, event.stream_epoch, event.capture_id


def _log_event(
    logger: ReplayLogger,
    event: MasterEvent,
    pose_keys: set[tuple[str, int, int]],
    depth_keys: set[tuple[str, int, int]],
) -> None:
    """Feed one master event through the same domain logger mapping as live."""
    if isinstance(event, VideoSampleEvent):
        camera: str = "arkit-rgb" if _capture_key(event) in pose_keys else "ultrawide"
        logger.log_video(event, camera=camera)
    elif isinstance(event, PoseSampleEvent):
        logger.log_pose(event)
    elif isinstance(event, ImuSampleEvent):
        logger.log_imu(event)
    elif isinstance(event, DepthSampleEvent):
        logger.log_depth(event, associated_with_pose=_capture_key(event) in pose_keys)
    elif isinstance(event, ConfidenceSampleEvent):
        logger.log_confidence(event, associated_with_depth=_capture_key(event) in depth_keys)


def replay_recording(
    root: Path,
    recording_id: str,
    output: Path,
    *,
    logger: ReplayLogger | None = None,
) -> int:
    """Replay accepted segments in order into a fresh derived RRD.

    Args:
        root: Transfer storage root containing ``accepted``.
        recording_id: Node-owned recording to replay.
        output: Destination RRD path. Ignored by an injected test logger.
        logger: Optional mapping-compatible logger test double.

    Returns:
        Number of supported authoritative messages replayed.
    """
    recording: rr.RecordingStream | None = None
    active_logger: ReplayLogger
    if logger is None:
        output.parent.mkdir(parents=True, exist_ok=True)
        recording = rr.RecordingStream(
            application_id="iphone-rerun-authoritative-replay",
            recording_id=uuid4().hex,
        )
        # A recording has one sink: calling binary_stream() here would
        # silently replace the file sink and drop every logged byte.
        recording.save(output)
        active_logger = VideoLogger(
            recording=recording,
            stream=_NullBinarySink(),
            _lock=Lock(),
        )
    else:
        active_logger = logger
    segments: list[Path] = accepted_segment_paths(root, recording_id)
    pose_keys: set[tuple[str, int, int]] = set()
    depth_keys: set[tuple[str, int, int]] = set()
    association_names: frozenset[str] = frozenset((
        pose_pb2.PoseSample.DESCRIPTOR.full_name,
        depth_pb2.DepthSample.DESCRIPTOR.full_name,
    ))
    for segment in segments:
        # Association pass: decode only pose/depth so video payloads are not
        # materialized twice per replay.
        for event in iter_segment_events(segment, only=association_names):
            if isinstance(event, PoseSampleEvent):
                pose_keys.add(_capture_key(event))
            elif isinstance(event, DepthSampleEvent):
                depth_keys.add(_capture_key(event))
    count: int = 0
    for segment in segments:
        for event in iter_segment_events(segment):
            _log_event(active_logger, event, pose_keys, depth_keys)
            count += 1
    if recording is not None:
        recording.flush()
    return count
