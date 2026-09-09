"""Derive a fresh Rerun recording from authoritative accepted MCAP."""

from pathlib import Path
from threading import Lock
from typing import Protocol, runtime_checkable
from uuid import uuid4

import rerun as rr

from iphone_rerun.mcap_events import (
    MasterEvent,
    accepted_segment_paths,
    iter_segment_events,
)
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.samples import (
    ArkitPoseEvent,
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    SampleEventBase,
    VideoSampleEvent,
)
from iphone_rerun.streams import (
    CameraMode,
    VIDEO_ULTRAWIDE,
    VIDEO_WIDE,
)
from iphone_rerun.v1 import depth_pb2, pose_pb2, video_pb2


class _NullBinarySink:
    """BinarySink stand-in for file replay; the file sink owns the bytes."""

    def read(self, *, flush: bool = True, flush_timeout_sec: float = 2.0) -> bytes | None:
        """Return nothing: file replay never drains viewer chunks."""
        del flush_timeout_sec
        return None


@runtime_checkable
class ReplayLogger(Protocol):
    """Existing VideoLogger event mapping consumed by authoritative replay."""

    def log_video(self, event: VideoSampleEvent, *, camera: CameraMode) -> None: ...
    def log_pose(self, event: PoseSampleEvent) -> None: ...
    def log_imu(self, event: ImuSampleEvent) -> None: ...
    def log_arkit_depth(self, event: DepthSampleEvent, pose: ArkitPoseEvent | None) -> None: ...
    def log_lidar_depth(self, event: DepthSampleEvent) -> None: ...
    def log_confidence(self, event: ConfidenceSampleEvent, *, associated_with_depth: bool) -> None: ...
    def on_calibration(self, event: CalibrationEvent) -> None: ...


def _capture_key(event: SampleEventBase) -> tuple[str, str, int, int]:
    """Return the node/epoch/capture association identity used by live mapping."""
    return event.node_id, event.session_id, event.stream_epoch, event.capture_id


def _epoch_key(event: SampleEventBase) -> tuple[str, str, int]:
    """Return the capture-run identity used for mode inventory."""
    return event.node_id, event.session_id, event.stream_epoch


def _log_event(
    logger: ReplayLogger,
    event: MasterEvent,
    poses_by_key: dict[tuple[str, str, int, int], ArkitPoseEvent],
    depth_keys: set[tuple[str, str, int, int]],
    dual_epochs: set[tuple[str, str, int]],
) -> None:
    """Feed one master event through the same domain logger mapping as live."""
    if isinstance(event, VideoSampleEvent):
        camera: CameraMode = (
            CameraMode.ARKIT
            if _capture_key(event) in poses_by_key
            else (
                CameraMode.DUAL
                if _epoch_key(event) in dual_epochs
                else CameraMode.ULTRAWIDE
            )
        )
        logger.log_video(event, camera=camera)
    elif isinstance(event, PoseSampleEvent):
        logger.log_pose(event)
    elif isinstance(event, ImuSampleEvent):
        logger.log_imu(event)
    elif isinstance(event, DepthSampleEvent):
        if _epoch_key(event) in dual_epochs:
            logger.log_lidar_depth(event)
        else:
            pose: ArkitPoseEvent | None = poses_by_key.get(_capture_key(event))
            logger.log_arkit_depth(event, pose)
    elif isinstance(event, ConfidenceSampleEvent):
        logger.log_confidence(event, associated_with_depth=_capture_key(event) in depth_keys)
    elif isinstance(event, CalibrationEvent):
        logger.on_calibration(event)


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
        replay_recording_id: str = uuid4().hex
        recording = rr.RecordingStream(
            application_id="iphone-rerun-authoritative-replay",
            recording_id=replay_recording_id,
        )
        # A recording has one sink: calling binary_stream() here would
        # silently replace the file sink and drop every logged byte.
        recording.save(output)
        active_logger = VideoLogger(
            recording=recording,
            stream=_NullBinarySink(),
            _lock=Lock(),
            application_id="iphone-rerun-authoritative-replay",
            _recording_id=replay_recording_id,
        )
    else:
        active_logger = logger
    segments: list[Path] = accepted_segment_paths(root, recording_id)
    poses_by_key: dict[tuple[str, str, int, int], ArkitPoseEvent] = {}
    depth_keys: set[tuple[str, str, int, int]] = set()
    video_topics_by_epoch: dict[tuple[str, str, int], set[str]] = {}
    inventory_names: frozenset[str] = frozenset((
        pose_pb2.PoseSample.DESCRIPTOR.full_name,
        depth_pb2.DepthSample.DESCRIPTOR.full_name,
        video_pb2.VideoSample.DESCRIPTOR.full_name,
    ))
    for segment in segments:
        # Association pass: decode only pose/depth so video payloads are not
        # materialized twice per replay.
        for event in iter_segment_events(segment, only=inventory_names):
            if isinstance(event, ArkitPoseEvent):
                poses_by_key[_capture_key(event)] = event
            elif isinstance(event, DepthSampleEvent):
                depth_keys.add(_capture_key(event))
            elif isinstance(event, VideoSampleEvent):
                video_topics_by_epoch.setdefault(_epoch_key(event), set()).add(event.stream_id)
    dual_epochs: set[tuple[str, str, int]] = {
        key
        for key, topics in video_topics_by_epoch.items()
        if {VIDEO_WIDE, VIDEO_ULTRAWIDE}.issubset(topics)
    }
    count: int = 0
    for segment in segments:
        for event in iter_segment_events(segment):
            _log_event(active_logger, event, poses_by_key, depth_keys, dual_epochs)
            count += 1
    if recording is not None:
        recording.flush()
    return count
