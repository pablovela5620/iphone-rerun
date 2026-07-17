"""Thread-safe bridge from ingest samples to a Rerun binary stream."""

from _thread import LockType
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Final, Protocol, Self, assert_never, runtime_checkable
from uuid import uuid4

import numpy as np
import rerun as rr
from rerun.recording_stream import BinaryStream

from iphone_rerun.arkit_logging import ArkitNodeLogger, ReplaySnapshot as ReplaySnapshot
from iphone_rerun.blueprint import make_node_blueprint
from iphone_rerun.camera_geometry import (
    B_YUP_FROM_ZUP_XYZW,
    C_DEVICE_FROM_RIG_XYZW,
    BlueprintLayout,
    NodeMode,
    calibration_key as _calibration_key,
    motion_rig_quaternion as _motion_rig_quaternion,
    pinhole_archetype as _pinhole_archetype,
    quaternion_multiply as _quaternion_multiply,
    scaled_pinhole as _scaled_pinhole,
)
from iphone_rerun.dual_logging import DepthMapSnapshot, DualRigLogger, MotionReplaySnapshot as MotionReplaySnapshot
from iphone_rerun.logging_queue import (
    DisposableEventQueue as DisposableEventQueue,
    LoggingEnvelope as LoggingEnvelope,
    RerunLogEvent as RerunLogEvent,
)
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
    DEPTH_LIDAR,
    arkit_pinhole_entity,
    arkit_pinhole_lowres_entity,
    dual_depth_entity,
    dual_video_entity,
)

TRAJECTORY_CAPACITY: Final[int] = 2000


def _mode_application_id(application_id: str, camera_mode: CameraMode | None) -> str:
    """Return the stable viewer application identifier for a capture mode."""
    match camera_mode:
        case CameraMode.ARKIT:
            return f"{application_id}-arkit"
        case CameraMode.DUAL:
            return f"{application_id}-dual"
        case CameraMode.ULTRAWIDE | None:
            return application_id
        case _ as unreachable:
            assert_never(unreachable)


@runtime_checkable
class RecordingSink(Protocol):
    """Rerun recording operations used by the coordinator mapping."""

    def set_time(self, timeline: str, *, duration: float) -> None:
        """Set the current duration timeline value."""

    def log(self, entity_path: str, archetype: Any, *, static: bool = False) -> None:
        """Log one archetype at an entity path."""

    def send_blueprint(self, blueprint: Any) -> None:
        """Send a viewer layout for the recording."""


@runtime_checkable
class BinarySink(Protocol):
    """Readable serialized Rerun stream boundary."""

    def read(self) -> bytes | None:
        """Read currently buffered bytes when available."""


@dataclass(slots=True)
class BlueprintSender:
    """Deduplicate and replay per-node viewer layouts."""

    recording: RecordingSink
    """Recording receiving viewer blueprints."""
    layouts_by_node: dict[str, BlueprintLayout] = field(default_factory=dict)
    """Latest layout sent for each node."""

    def reset(self, recording: RecordingSink) -> None:
        """Reset layout state and switch the recording sink."""
        self.recording = recording
        self.layouts_by_node.clear()

    def send(
        self,
        node_id: str,
        camera: CameraMode,
        *,
        has_depth: bool | None = None,
        force: bool = False,
    ) -> None:
        """Send one changed layout, preserving same-mode depth when omitted."""
        existing: BlueprintLayout | None = self.layouts_by_node.get(node_id)
        resolved_depth: bool = (
            existing.has_depth
            if has_depth is None and existing is not None and existing.camera == camera
            else bool(has_depth)
        )
        layout: BlueprintLayout = BlueprintLayout(camera=camera, has_depth=resolved_depth)
        if force or existing != layout:
            self.recording.send_blueprint(make_node_blueprint(node_id, camera, has_depth=resolved_depth))
            self.layouts_by_node[node_id] = layout

    def replay(self) -> None:
        """Resend every current layout for a late-joining viewer."""
        for node_id, layout in sorted(self.layouts_by_node.items()):
            self.send(node_id, layout.camera, has_depth=layout.has_depth, force=True)


@dataclass(slots=True)
class VideoLogger:
    """Log samples and expose serialized RRD bytes through one lock.

    The facade owns the only lock. It sets time and calls both mode loggers
    while holding that lock, so extracted collaborators never synchronize
    independently or alter the original ingest/viewer serialization boundary.
    """

    recording: RecordingSink
    """Recording receiving video and status archetypes."""
    stream: BinarySink
    """In-memory binary sink used by the embedded viewer."""
    _lock: LockType
    """Lock serializing the ingest producer and viewer consumer."""
    application_id: str
    """Stable base used to derive mode-scoped application identifiers."""
    _recording_id: str
    """Identifier of the active viewer recording."""
    _pending_bytes: bytes = b""
    """Unread tail bytes retained across rotation."""
    _base_timestamp_ns_by_node: dict[str, int] = field(default_factory=dict)
    """First source timestamp per node."""
    _latest_time_seconds: float = 0.0
    """Latest normalized timeline position."""
    trajectory_capacity: int = TRAJECTORY_CAPACITY
    """Maximum positions retained in each trajectory."""
    _latest_time_seconds_by_node: dict[str, float] = field(default_factory=dict)
    """Latest normalized logged time per node."""
    _mode_by_node: dict[str, NodeMode] = field(default_factory=dict)
    """Latest run and camera mode per node."""
    _arkit: ArkitNodeLogger = field(init=False)
    """ARKit state owner, always called under ``_lock``."""
    _dual: DualRigLogger = field(init=False)
    """Dual-rig state owner, always called under ``_lock``."""
    _blueprints: BlueprintSender = field(init=False)
    """Blueprint state owner, always called under ``_lock``."""

    def __post_init__(self) -> None:
        """Build mode-specific state owners."""
        self._arkit = ArkitNodeLogger(self.recording, self.trajectory_capacity)
        self._dual = DualRigLogger(self.recording)
        self._blueprints = BlueprintSender(self.recording)

    @classmethod
    def create(cls, application_id: str) -> Self:
        """Create a recording backed by a readable binary stream."""
        recording_id: str = uuid4().hex
        recording: rr.RecordingStream = rr.RecordingStream(application_id=application_id, recording_id=recording_id)
        stream: BinaryStream = recording.binary_stream()
        return cls(recording, stream, Lock(), application_id, recording_id)

    @property
    def recording_id(self) -> str:
        """Return the identifier of the active viewer recording."""
        with self._lock:
            return self._recording_id

    def rotate_recording(self, camera_mode: CameraMode | None = None) -> str:
        """Start a fresh viewer recording while preserving unread old bytes."""
        with self._lock:
            old_tail: bytes | None = self.stream.read(flush_timeout_sec=2.0)  # type: ignore[call-arg]
            if old_tail is not None:
                self._pending_bytes += old_tail
            recording_id: str = uuid4().hex
            recording: rr.RecordingStream = rr.RecordingStream(
                application_id=_mode_application_id(self.application_id, camera_mode), recording_id=recording_id
            )
            self.recording = recording
            self.stream = recording.binary_stream()
            self._recording_id = recording_id
            self._reset_recording_state()
            return recording_id

    def _reset_recording_state(self) -> None:
        """Reset facade and collaborator state for a new recording."""
        self._base_timestamp_ns_by_node.clear()
        self._latest_time_seconds = 0.0
        self._latest_time_seconds_by_node.clear()
        self._mode_by_node.clear()
        self._arkit.reset(self.recording)
        self._dual.reset(self.recording)
        self._blueprints.reset(self.recording)

    def _sync_recording_sinks(self) -> None:
        """Honor public recording replacement without changing owned state."""
        self._arkit.recording = self.recording
        self._dual.recording = self.recording
        self._blueprints.recording = self.recording

    def log_sample(self, sample: VideoSampleEvent) -> None:
        """Log one H.264 access unit in fallback ultrawide mode."""
        self.log_video(sample, camera=CameraMode.ULTRAWIDE)

    def log_video(self, sample: VideoSampleEvent, *, camera: CameraMode) -> None:
        """Log one video sample immediately to its node-and-mode entity."""
        stream_camera: str = sample.stream_id.removeprefix("video/")
        match camera:
            case CameraMode.ARKIT:
                entity_path: str = f"{arkit_pinhole_entity(sample.node_id)}/video"
            case CameraMode.DUAL | CameraMode.ULTRAWIDE:
                entity_path = dual_video_entity(sample.node_id, stream_camera)
            case _ as unreachable:
                assert_never(unreachable)
        with self._lock:
            self._sync_recording_sinks()
            relative_seconds: float = self._set_time(sample)
            self._dual.log_video_calibration(sample)
            self._record_mode(sample, camera)
            self.recording.log(
                entity_path,
                rr.VideoStream(codec=rr.VideoCodec.H264, sample=sample.payload, is_keyframe=sample.keyframe),
            )
            self._arkit.update_replay_time(sample.node_id, sample.stream_epoch, relative_seconds)

    def on_calibration(self, calibration: CalibrationEvent) -> None:
        """Cache one epoch calibration and log it only in its active epoch."""
        with self._lock:
            self._sync_recording_sinks()
            depth: DepthMapSnapshot | None = self._dual.cache_calibration(calibration)
            if calibration.stream_id == DEPTH_LIDAR:
                if depth is not None:
                    self._set_node_time(calibration.node_id, depth.source_timestamp_ns)
                    self._dual.ensure_lowres_pinhole(
                        calibration.node_id, calibration.session_id, calibration.stream_epoch, depth
                    )
                return
            self._dual.log_calibration_if_active(calibration, self._mode_by_node)

    def log_pose(self, sample: PoseSampleEvent) -> None:
        """Log one pose sample immediately at its own source timestamp."""
        with self._lock:
            self._sync_recording_sinks()
            relative_seconds: float = self._set_time(sample)
            if isinstance(sample, MotionAttitudeEvent):
                self._record_mode(sample, CameraMode.DUAL)
                self._dual.log_motion_pose(sample, relative_seconds)
            else:
                self._record_mode(sample, CameraMode.ARKIT)
                self._arkit.log_pose(sample, relative_seconds)

    def log_imu(self, sample: ImuSampleEvent) -> None:
        """Log raw acceleration and angular velocity as scalar components."""
        with self._lock:
            self._sync_recording_sinks()
            self._set_time(sample)
            axis: str
            value: float
            for axis, value in zip("xyz", sample.acceleration_xyz, strict=True):
                self.recording.log(f"imu/accel/{axis}", rr.Scalars(value))
            for axis, value in zip("xyz", sample.angular_velocity_xyz, strict=True):
                self.recording.log(f"imu/gyro/{axis}", rr.Scalars(value))

    def log_arkit_depth(self, sample: DepthSampleEvent, pose: ArkitPoseEvent | None) -> None:
        """Log ARKit depth at its posed or standalone entity path."""
        entity_path: str = (
            f"{arkit_pinhole_lowres_entity(sample.node_id)}/depth"
            if pose is not None
            else f"depth/{sample.node_id}"
        )
        with self._lock:
            self._sync_recording_sinks()
            self._set_time(sample)
            if pose is not None:
                self._arkit.ensure_lowres_pinhole(sample, pose)
            self._log_depth_image(sample, entity_path)

    def log_lidar_depth(self, sample: DepthSampleEvent) -> None:
        """Log dual-camera LiDAR depth and retain its calibration snapshot."""
        with self._lock:
            self._sync_recording_sinks()
            self._set_time(sample)
            depth: DepthMapSnapshot = self._dual.remember_depth(sample)
            self._blueprints.send(sample.node_id, CameraMode.DUAL, has_depth=True)
            self._dual.ensure_lowres_pinhole(sample.node_id, sample.session_id, sample.stream_epoch, depth)
            self._log_depth_image(sample, dual_depth_entity(sample.node_id))

    def _log_depth_image(self, sample: DepthSampleEvent, entity_path: str) -> None:
        """Log one depth image while the facade lock is held."""
        depth_hw: np.ndarray = np.ndarray(
            shape=(sample.height, sample.width), dtype="<u2", buffer=sample.data, strides=(sample.row_stride_bytes, 2)
        )
        if sample.row_stride_bytes != sample.width * 2:
            depth_hw = depth_hw.copy()
        self.recording.log(entity_path, rr.DepthImage(depth_hw, meter=1000.0))

    def log_depth_pinhole(self, sample: DepthSampleEvent, associated_pose: ArkitPoseEvent) -> None:
        """Backfill exact-pose low-resolution intrinsics at the depth timestamp."""
        with self._lock:
            self._sync_recording_sinks()
            self._set_time(sample)
            self._arkit.ensure_lowres_pinhole(sample, associated_pose)

    def log_confidence(self, sample: ConfidenceSampleEvent, *, associated_with_depth: bool) -> None:
        """Log categorical ARKit confidence with low/medium/high annotations."""
        with self._lock:
            self._sync_recording_sinks()
            self._set_time(sample)
            self._arkit.log_confidence(sample, associated_with_depth)

    def log_frame(self, frame: AssociatedFrame) -> None:
        """Log one associated, video-only, or pose-only capture."""
        if frame.video is None and frame.pose is None:
            raise ValueError("associated frame must contain video or pose")
        if frame.pose is not None:
            self.log_pose(frame.pose)
        if frame.video is not None:
            self.log_video(frame.video, camera=CameraMode.ARKIT if frame.pose is not None else CameraMode.ULTRAWIDE)

    def _set_time(
        self, sample: VideoSampleEvent | PoseSampleEvent | ImuSampleEvent | DepthSampleEvent | ConfidenceSampleEvent
    ) -> float:
        """Set the normalized per-node source-timestamp timeline."""
        return self._set_node_time(sample.node_id, sample.source_timestamp_ns)

    def _set_node_time(self, node_id: str, source_timestamp_ns: int) -> float:
        """Set normalized time from payload-free node timestamp metadata."""
        base_timestamp_ns: int = self._base_timestamp_ns_by_node.setdefault(node_id, source_timestamp_ns)
        relative_seconds: float = (source_timestamp_ns - base_timestamp_ns) / 1_000_000_000.0
        self._latest_time_seconds = relative_seconds
        self._latest_time_seconds_by_node[node_id] = relative_seconds
        self.recording.set_time("video", duration=relative_seconds)
        return relative_seconds

    def _record_mode(self, sample: VideoSampleEvent | PoseSampleEvent, camera: CameraMode) -> None:
        """Track node mode and discard snapshots invalidated by transitions."""
        previous: NodeMode | None = self._mode_by_node.get(sample.node_id)
        match camera:
            case CameraMode.DUAL:
                self._arkit.clear_replay(sample.node_id)
                if previous is not None and not previous.matches_run(sample.session_id, sample.stream_epoch):
                    self._dual.clear_motion_replay(sample.node_id)
            case CameraMode.ARKIT | CameraMode.ULTRAWIDE:
                self._dual.clear_motion_replay(sample.node_id)
                if previous is not None and not previous.matches_run(sample.session_id, sample.stream_epoch):
                    self._arkit.clear_replay(sample.node_id)
            case _ as unreachable:
                assert_never(unreachable)
        self._mode_by_node[sample.node_id] = NodeMode(sample.session_id, sample.stream_epoch, camera)
        self._blueprints.send(sample.node_id, camera)

    def replay_static_state(self) -> None:
        """Re-log complete current state for every node and mode."""
        with self._lock:
            self._sync_recording_sinks()
            self._blueprints.replay()
            self._dual.replay_depth_geometry()
            self._arkit.replay_static_state()
            self._dual.replay_motion_and_calibrations(self._mode_by_node)

    def drain(self) -> bytes:
        """Read currently buffered RRD bytes without blocking."""
        with self._lock:
            chunk: bytes | None = self.stream.read(flush_timeout_sec=2.0)  # type: ignore[call-arg]
            pending: bytes = self._pending_bytes
            self._pending_bytes = b""
        return pending + (b"" if chunk is None else chunk)

    def log_status(self, message: str) -> None:
        """Log a status message at the latest video timeline position."""
        with self._lock:
            self.recording.set_time("video", duration=self._latest_time_seconds)
            self.recording.log("status", rr.TextLog(message))
