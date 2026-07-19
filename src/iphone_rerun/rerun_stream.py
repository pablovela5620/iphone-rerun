"""Thread-safe bridge from ingest samples to a Rerun binary stream."""

import time
from _thread import LockType
from collections.abc import Sequence
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Final, Protocol, Self, assert_never, runtime_checkable
from uuid import uuid4

import numpy as np
import rerun as rr
from rerun.recording_stream import BinaryStream

from iphone_rerun.alignment import (
    AlignmentFrameObservation,
    AlignmentFreeze,
    AlignmentProjection,
)
from iphone_rerun.apriltag.viz import (
    log_board_static,
    log_detections_2d,
    log_projected_board_2d,
)
from iphone_rerun.arkit_logging import ArkitNodeLogger
from iphone_rerun.board import AprilTagBoardSpec
from iphone_rerun.blueprint import BlueprintSender
from iphone_rerun.camera_geometry import NodeMode, gravity_alignment_rotation
from iphone_rerun.clock_map import (
    ClockRegistry,
    ClockSync,
    MappedTime,
    NodeClockMapper,
)
from iphone_rerun.dual_logging import DepthMapSnapshot, DualRigLogger
from iphone_rerun.rig_schema import RIG_SCHEMA_VERSION, RigDescriptor, RigRegistry, camera_count, entity_id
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
    dual_pinhole_entity,
    dual_video_entity,
)

TRAJECTORY_CAPACITY: Final[int] = 2000
NODE_PALETTE: Final[tuple[tuple[int, int, int], ...]] = (
    (0, 114, 178),
    (230, 159, 0),
    (0, 158, 115),
    (204, 121, 167),
    (86, 180, 233),
    (213, 94, 0),
    (240, 228, 66),
    (0, 0, 0),
)
"""Colorblind-safe node identity colors in first-seen order."""


def _mode_application_id(
    application_id: str,
    camera_modes: Sequence[CameraMode | str],
) -> str:
    """Return the viewer application identifier for a node-mode multiset."""
    tokens: list[str] = []
    camera_mode: CameraMode | str
    for camera_mode in camera_modes:
        match camera_mode:
            case CameraMode.ARKIT:
                tokens.append("arkit")
            case CameraMode.DUAL:
                tokens.append("dual")
            case CameraMode.ULTRAWIDE:
                tokens.append("ultrawide")
            case _:
                tokens.append("legacy")
    if not tokens:
        return application_id
    token_suffix: str = "+".join(sorted(tokens))
    return f"{application_id}-{token_suffix}"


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
    clock_registry: ClockRegistry = field(default_factory=ClockRegistry)
    """Latest node-to-coordinator clock mappings."""
    _pending_bytes: bytes = b""
    """Unread tail bytes retained across rotation."""
    _base_mapped_ns: int | None = None
    """First coordinator-mapped timestamp shared by every node."""
    _logged_sync_by_node: dict[str, ClockSync] = field(default_factory=dict)
    """Last synchronization values emitted into this recording."""
    _clock_mapper: NodeClockMapper = field(init=False)
    """Recording-scoped canonical synchronized and arrival clock mapper."""
    _color_by_node: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    """Stable first-seen identity color for each node in this recording."""
    _styled_imu_paths: set[str] = field(default_factory=set)
    """IMU scalar entities whose static series style has been logged."""
    _latest_time_seconds: float = 0.0
    """Latest normalized timeline position."""
    trajectory_capacity: int = TRAJECTORY_CAPACITY
    """Maximum positions retained in each trajectory."""
    _mode_by_node: dict[str, NodeMode] = field(default_factory=dict)
    """Latest run and camera mode per node."""
    rigs: RigRegistry = field(default_factory=RigRegistry)
    """Recording-scoped node-to-rig join-order mapping."""
    _world_logged: bool = False
    """Whether shared-world coordinates were emitted for this recording."""
    _alignment_frozen_nodes: set[str] = field(default_factory=set)
    """Nodes whose capture-scoped alignment callback was already applied."""
    _gravity_aligned: bool = False
    """Whether the world was already rotated onto measured gravity up."""
    _arkit: ArkitNodeLogger = field(init=False)
    """ARKit state owner, always called under ``_lock``."""
    _dual: DualRigLogger = field(init=False)
    """Dual-rig state owner, always called under ``_lock``."""
    _blueprints: BlueprintSender = field(init=False)
    """Blueprint state owner, always called under ``_lock``."""

    def __post_init__(self) -> None:
        """Build mode-specific state owners."""
        self._arkit = ArkitNodeLogger(self.recording, self.trajectory_capacity, self.rigs)
        self._dual = DualRigLogger(self.recording, self.rigs)
        self._blueprints = BlueprintSender(self.recording)
        self._clock_mapper = NodeClockMapper(self.clock_registry)

    @classmethod
    def create(cls, application_id: str, clock_registry: ClockRegistry | None = None) -> Self:
        """Create a recording backed by a readable binary stream."""
        recording_id: str = uuid4().hex
        recording: rr.RecordingStream = rr.RecordingStream(application_id=application_id, recording_id=recording_id)
        stream: BinaryStream = recording.binary_stream()
        registry: ClockRegistry = clock_registry if clock_registry is not None else ClockRegistry()
        return cls(recording, stream, Lock(), application_id, recording_id, clock_registry=registry)

    @property
    def recording_id(self) -> str:
        """Return the identifier of the active viewer recording."""
        with self._lock:
            return self._recording_id

    def rotate_recording(
        self,
        camera_modes: Sequence[CameraMode | str] = (),
    ) -> str:
        """Start a fresh viewer recording while preserving unread old bytes."""
        with self._lock:
            old_tail: bytes | None = self.stream.read(flush_timeout_sec=2.0)  # type: ignore[call-arg]
            if old_tail is not None:
                self._pending_bytes += old_tail
            recording_id: str = uuid4().hex
            recording: rr.RecordingStream = rr.RecordingStream(
                application_id=_mode_application_id(self.application_id, camera_modes), recording_id=recording_id
            )
            self.recording = recording
            self.stream = recording.binary_stream()
            self._recording_id = recording_id
            self._reset_recording_state()
            return recording_id

    def _reset_recording_state(self) -> None:
        """Reset facade and collaborator state for a new recording."""
        self._base_mapped_ns = None
        self._logged_sync_by_node.clear()
        self._clock_mapper.reset()
        self._color_by_node.clear()
        self._styled_imu_paths.clear()
        self._latest_time_seconds = 0.0
        self._mode_by_node.clear()
        self.rigs.clear()
        self._world_logged = False
        self._alignment_frozen_nodes.clear()
        self._gravity_aligned = False
        self._arkit.reset(self.recording)
        self._dual.reset(self.recording)
        self._blueprints.reset(self.recording)

    def register_node(self, node_id: str, mode: CameraMode | str) -> str:
        """Assign a recording-local rig index and log its static schema metadata."""
        with self._lock:
            descriptor: RigDescriptor = self._register_node_locked(node_id, mode)
            return descriptor.entity_id

    def _register_node_locked(self, node_id: str, mode: CameraMode | str) -> RigDescriptor:
        """Register one rig while the facade lock is already held."""
        descriptor: RigDescriptor
        changed: bool
        descriptor, changed = self.rigs.register(node_id, mode)
        if not self._world_logged:
            self.recording.log("world", rr.ViewCoordinates.RIGHT_HAND_Y_UP, static=True)
            self._world_logged = True
        if changed:
            self._log_rig_metadata(descriptor)
        return descriptor

    def _log_rig_metadata(self, descriptor: RigDescriptor) -> None:
        """Log one rig's static schema metadata while the facade lock is held."""
        self.recording.log(
            descriptor.path,
            rr.AnyValues(
                schema_version=RIG_SCHEMA_VERSION,
                node_id=descriptor.node_id,
                mode=str(descriptor.mode),
                reference=entity_id("cam", descriptor.rig.calibration.reference_index),
                num_cameras=camera_count(descriptor.mode),
            ),
            static=True,
        )

    def replace_recording(self, recording: RecordingSink, stream: BinarySink) -> None:
        """Replace the recording and stream sinks without resetting owned state."""
        with self._lock:
            self.recording = recording
            self.stream = stream
            self._arkit.recording = recording
            self._dual.recording = recording
            self._blueprints.recording = recording

    def log_sample(self, sample: VideoSampleEvent) -> None:
        """Log one H.264 access unit in fallback ultrawide mode."""
        self.log_video(sample, camera=CameraMode.ULTRAWIDE)

    def log_video(
        self,
        sample: VideoSampleEvent,
        *,
        camera: CameraMode | str,
    ) -> None:
        """Log one video sample immediately to its node-and-mode entity."""
        with self._lock:
            descriptor: RigDescriptor = self._register_node_locked(sample.node_id, camera)
            relative_seconds: float = self._set_time(sample)
            stream_camera: str = sample.stream_id.removeprefix("video/")
            match camera:
                case CameraMode.ARKIT:
                    entity_path: str = f"{arkit_pinhole_entity(descriptor.entity_id)}/video"
                case CameraMode.DUAL:
                    entity_path = dual_video_entity(descriptor.entity_id, stream_camera)
                case CameraMode.ULTRAWIDE:
                    entity_path = f"{arkit_pinhole_entity(descriptor.entity_id)}/video"
                case _:
                    entity_path = f"{arkit_pinhole_entity(descriptor.entity_id)}/video"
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
            mode: CameraMode | str = (
                self._mode_by_node[calibration.node_id].camera
                if calibration.node_id in self._mode_by_node
                else CameraMode.DUAL
            )
            self._register_node_locked(calibration.node_id, mode)
            depth: DepthMapSnapshot | None = self._dual.cache_calibration(calibration)
            if calibration.stream_id == DEPTH_LIDAR:
                if depth is not None:
                    self._set_node_time(calibration.node_id, depth.source_timestamp_ns)
                    self._dual.ensure_lowres_pinhole(
                        calibration.node_id,
                        calibration.session_id,
                        calibration.control_generation,
                        calibration.stream_epoch,
                        depth,
                    )
                return
            self._dual.log_calibration_if_active(calibration, self._mode_by_node)

    def log_pose(self, sample: PoseSampleEvent) -> None:
        """Log one pose sample immediately at its own source timestamp."""
        with self._lock:
            camera: CameraMode = CameraMode.DUAL if isinstance(sample, MotionAttitudeEvent) else CameraMode.ARKIT
            self._register_node_locked(sample.node_id, camera)
            relative_seconds: float = self._set_time(sample)
            if isinstance(sample, MotionAttitudeEvent):
                self._record_mode(sample, CameraMode.DUAL)
            else:
                self._record_mode(sample, CameraMode.ARKIT)
                self._arkit.log_pose(sample, relative_seconds)

    def on_alignment_board(self, board: AprilTagBoardSpec) -> None:
        """Log capture-static board geometry in the shared world."""
        with self._lock:
            if not self._world_logged:
                self.recording.log("world", rr.ViewCoordinates.RIGHT_HAND_Y_UP, static=True)
                self._world_logged = True
            log_board_static(self.recording, board)

    def on_alignment_detections(self, observation: AlignmentFrameObservation) -> None:
        """Log 2D tag QA overlays at the sampled frame timestamp."""
        with self._lock:
            descriptor: RigDescriptor = self._register_node_locked(
                observation.frame.node_id,
                observation.mode,
            )
            self._set_node_time(
                observation.frame.node_id,
                observation.frame.source_timestamp_ns,
            )
            pinhole_path: str = self._alignment_pinhole_path(
                descriptor.entity_id,
                observation.lens,
                observation.mode,
            )
            log_detections_2d(self.recording, pinhole_path, observation.detections)

    def on_alignment_projection(self, projection: AlignmentProjection) -> None:
        """Log a solved projected-board QA overlay once at freeze."""
        with self._lock:
            descriptor: RigDescriptor = self._register_node_locked(
                projection.frame.node_id,
                projection.mode,
            )
            self._set_node_time(
                projection.frame.node_id,
                projection.frame.source_timestamp_ns,
            )
            pinhole_path: str = self._alignment_pinhole_path(
                descriptor.entity_id,
                projection.lens,
                projection.mode,
            )
            log_projected_board_2d(
                self.recording,
                pinhole_path,
                projection.board,
                projection.solve.cam_T_board,
                projection.intrinsics,
            )

    def on_alignment_freeze(self, freeze: AlignmentFreeze) -> None:
        """Rebase ARKit or log one parked dual-rig transform at freeze."""
        with self._lock:
            if freeze.node_id in self._alignment_frozen_nodes:
                return
            descriptor: RigDescriptor = self._register_node_locked(freeze.node_id, freeze.mode)
            timestamp_ns: int = (
                freeze.paired_pose_timestamp_ns
                if freeze.mode == CameraMode.ARKIT and freeze.paired_pose_timestamp_ns is not None
                else freeze.source_timestamp_ns
            )
            relative_seconds: float = self._set_node_time(freeze.node_id, timestamp_ns)
            if freeze.mode == CameraMode.ARKIT:
                self._arkit.freeze_alignment(
                    freeze.node_id,
                    freeze.frozen_transform,
                    freeze.world_T_rig_at_freeze,
                    relative_seconds,
                )
                if not self._gravity_aligned:
                    # frozen_transform is world_T_vioworld; ARKit's vioworld +Y
                    # is gravity up, so its image in board coordinates levels
                    # the whole scene regardless of how the board is mounted.
                    up_world: np.ndarray = freeze.frozen_transform[:3, :3] @ np.asarray(
                        [0.0, 1.0, 0.0], dtype=np.float64
                    )
                    self.recording.log(
                        "world",
                        rr.Transform3D(mat3x3=gravity_alignment_rotation(up_world)),
                        static=True,
                    )
                    self.recording.log("/", rr.ViewCoordinates.RIGHT_HAND_Y_UP, static=True)
                    self._gravity_aligned = True
            else:
                self.recording.log(
                    descriptor.path,
                    rr.Transform3D(
                        translation=freeze.world_T_rig_at_freeze[:3, 3],
                        mat3x3=freeze.world_T_rig_at_freeze[:3, :3],
                    ),
                )
                self.rigs.set_pose_matrix(freeze.node_id, freeze.world_T_rig_at_freeze)
            self._alignment_frozen_nodes.add(freeze.node_id)

    @staticmethod
    def _alignment_pinhole_path(
        rig_id: str,
        lens: str,
        mode: CameraMode | str,
    ) -> str:
        """Return the source pinhole path for an alignment overlay."""
        if mode == CameraMode.DUAL:
            return dual_pinhole_entity(rig_id, lens)
        return arkit_pinhole_entity(rig_id)

    def log_imu(self, sample: ImuSampleEvent) -> None:
        """Log raw acceleration and angular velocity as scalar components."""
        with self._lock:
            mode: CameraMode | str = sample.admission_camera or CameraMode.ARKIT
            descriptor: RigDescriptor = self._register_node_locked(sample.node_id, mode)
            self._set_time(sample)
            color_rgb: tuple[int, int, int] = self._node_color(sample.node_id)
            axis: str
            value: float
            for axis, value in zip("xyz", sample.acceleration_xyz, strict=True):
                entity_path: str = f"{descriptor.path}/imu_00/accel/{axis}"
                self._ensure_imu_style(entity_path, sample.node_id, "accel", axis, color_rgb)
                self.recording.log(entity_path, rr.Scalars(value))
            for axis, value in zip("xyz", sample.angular_velocity_xyz, strict=True):
                entity_path = f"{descriptor.path}/imu_00/gyro/{axis}"
                self._ensure_imu_style(entity_path, sample.node_id, "gyro", axis, color_rgb)
                self.recording.log(entity_path, rr.Scalars(value))

    def _node_color(self, node_id: str) -> tuple[int, int, int]:
        """Return the recording-stable palette color assigned to one node."""
        color_rgb: tuple[int, int, int] | None = self._color_by_node.get(node_id)
        if color_rgb is None:
            color_rgb = NODE_PALETTE[len(self._color_by_node) % len(NODE_PALETTE)]
            self._color_by_node[node_id] = color_rgb
            self._arkit.set_node_color(node_id, color_rgb)
        return color_rgb

    def _ensure_imu_style(
        self,
        entity_path: str,
        node_id: str,
        measurement: str,
        axis: str,
        color_rgb: tuple[int, int, int],
    ) -> None:
        """Log one static series style for an IMU scalar entity."""
        if entity_path not in self._styled_imu_paths:
            self.recording.log(
                entity_path,
                rr.SeriesLines(colors=[color_rgb], names=[f"{node_id} {measurement} {axis}"]),
                static=True,
            )
            self._styled_imu_paths.add(entity_path)

    def log_arkit_depth(self, sample: DepthSampleEvent, pose: ArkitPoseEvent | None) -> None:
        """Log ARKit depth at its posed or standalone entity path."""
        with self._lock:
            descriptor: RigDescriptor = self._register_node_locked(sample.node_id, CameraMode.ARKIT)
            self._set_time(sample)
            entity_path: str = f"{arkit_pinhole_lowres_entity(descriptor.entity_id)}/depth"
            self._blueprints.observe_depth(sample.node_id, descriptor.entity_id, CameraMode.ARKIT)
            if pose is not None:
                self._arkit.ensure_lowres_pinhole(sample, pose)
            self._log_depth_image(sample, entity_path)

    def log_lidar_depth(self, sample: DepthSampleEvent) -> None:
        """Log dual-camera LiDAR depth and retain its calibration snapshot."""
        with self._lock:
            descriptor: RigDescriptor = self._register_node_locked(sample.node_id, CameraMode.DUAL)
            self._set_time(sample)
            depth: DepthMapSnapshot = self._dual.remember_depth(sample)
            self._blueprints.observe_depth(sample.node_id, descriptor.entity_id, CameraMode.DUAL)
            self._dual.ensure_lowres_pinhole(
                sample.node_id,
                sample.session_id,
                sample.control_generation,
                sample.stream_epoch,
                depth,
            )
            self._log_depth_image(sample, dual_depth_entity(descriptor.entity_id))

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
            self._register_node_locked(sample.node_id, CameraMode.ARKIT)
            self._set_time(sample)
            self._arkit.ensure_lowres_pinhole(sample, associated_pose)

    def log_confidence(self, sample: ConfidenceSampleEvent, *, associated_with_depth: bool) -> None:
        """Log categorical ARKit confidence with low/medium/high annotations."""
        with self._lock:
            self._register_node_locked(sample.node_id, CameraMode.ARKIT)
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
        """Set the normalized shared timeline using sample receive metadata."""
        arrival_ns: int = round(sample.receive_monotonic * 1_000_000_000.0)
        return self._set_node_time(sample.node_id, sample.source_timestamp_ns, arrival_ns=arrival_ns)

    def _set_node_time(self, node_id: str, source_timestamp_ns: int, *, arrival_ns: int | None = None) -> float:
        """Map one node timestamp onto the recording's shared timeline."""
        received_ns: int = time.monotonic_ns() if arrival_ns is None else arrival_ns
        mapped: MappedTime = self._clock_mapper.map_sample(
            node_id,
            source_ns=source_timestamp_ns,
            receive_ns=received_ns,
        )
        mapped_ns: int = mapped.coordinator_ns
        sync: ClockSync | None = mapped.sync
        if self._base_mapped_ns is None:
            self._base_mapped_ns = mapped_ns
        relative_seconds: float = (mapped_ns - self._base_mapped_ns) / 1_000_000_000.0
        self._latest_time_seconds = relative_seconds
        self.recording.set_time("video", duration=relative_seconds)
        if sync is not None and self._logged_sync_by_node.get(node_id) != sync:
            rig_path: str = self.rigs.descriptor(node_id).path
            self.recording.log(f"{rig_path}/sync/offset_ms", rr.Scalars(sync.offset_ns / 1_000_000.0))
            self.recording.log(
                f"{rig_path}/sync/uncertainty_ms", rr.Scalars(sync.uncertainty_ns / 1_000_000.0)
            )
            self._logged_sync_by_node[node_id] = sync
        return relative_seconds

    def _record_mode(
        self,
        sample: VideoSampleEvent | PoseSampleEvent,
        camera: CameraMode | str,
    ) -> None:
        """Track node mode and discard snapshots invalidated by transitions."""
        self._node_color(sample.node_id)
        self._register_node_locked(sample.node_id, camera)
        previous: NodeMode | None = self._mode_by_node.get(sample.node_id)
        run_changed: bool = previous is not None and not previous.matches_run(
            sample.session_id,
            sample.control_generation,
            sample.stream_epoch,
        )
        if run_changed:
            self._arkit.reset_run(sample.node_id)
            self._dual.reset_run(sample.node_id)
            self._alignment_frozen_nodes.discard(sample.node_id)
        match camera:
            case CameraMode.DUAL:
                self._arkit.clear_replay(sample.node_id)
            case CameraMode.ARKIT | CameraMode.ULTRAWIDE:
                if run_changed:
                    self._arkit.clear_replay(sample.node_id)
            case _:
                if run_changed:
                    self._arkit.clear_replay(sample.node_id)
        self._mode_by_node[sample.node_id] = NodeMode(
            sample.session_id,
            sample.stream_epoch,
            sample.control_generation,
            camera,
        )
        descriptor: RigDescriptor = self.rigs.descriptor(sample.node_id)
        self._blueprints.observe_camera(sample.node_id, descriptor.entity_id, camera)

    def replay_static_state(self) -> None:
        """Re-log complete current state for every node and mode."""
        with self._lock:
            self.recording.log("world", rr.ViewCoordinates.RIGHT_HAND_Y_UP, static=True)
            for descriptor in self.rigs.descriptors():
                self._log_rig_metadata(descriptor)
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
