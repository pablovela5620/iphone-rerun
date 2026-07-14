"""Thread-safe bridge from ingest samples to a Rerun binary stream."""

from _thread import LockType
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from threading import Condition, Lock
from time import monotonic
from typing import Any, Final, Protocol, Self, TypeAlias, runtime_checkable
from uuid import uuid4

import numpy as np
import rerun as rr
from rerun.recording_stream import BinaryStream

from iphone_rerun.blueprint import make_node_blueprint
from iphone_rerun.samples import (
    AssociatedFrame,
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)

TRAJECTORY_CAPACITY: Final[int] = 2000
# Rebuilding a growing LineStrips3D is O(n) per pose; at 30 Hz, log it at 5 Hz.
TRAJECTORY_LOG_STRIDE: Final[int] = 6

WorldKey: TypeAlias = tuple[str, int]
CalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int]]
RerunLogEvent: TypeAlias = (
    VideoSampleEvent
    | PoseSampleEvent
    | ImuSampleEvent
    | DepthSampleEvent
    | ConfidenceSampleEvent
)


@dataclass(frozen=True, slots=True)
class LoggingEnvelope:
    """Immutable logging context captured when the coordinator admits an event."""

    event: RerunLogEvent
    """Accepted typed sample."""
    camera: str
    """Camera mode active at admission time."""
    control_generation: int
    """Control-connection generation active at admission time."""


class DisposableEventQueue:
    """Bounded live-logging queue that preferentially evicts old images.

    Live visualization is disposable: when saturated, the oldest queued image
    is dropped. Latest pose/calibration state is coalesced in a separate,
    non-droppable slot per node epoch. Other incoming events are counted and
    dropped when no image can be evicted.
    """

    def __init__(self, capacity: int) -> None:
        """Create an empty queue with a positive fixed capacity."""
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._capacity: int = capacity
        self._events: deque[LoggingEnvelope] = deque()
        self._latest_pose_by_world: OrderedDict[WorldKey, LoggingEnvelope] = OrderedDict()
        self._condition: Condition = Condition()
        self._dropped_events: int = 0

    @property
    def dropped_events(self) -> int:
        """Return the number of events discarded under saturation."""
        with self._condition:
            return self._dropped_events

    def put(self, envelope: LoggingEnvelope) -> bool:
        """Enqueue without blocking, evicting the oldest image if necessary."""
        with self._condition:
            if isinstance(envelope.event, PoseSampleEvent):
                stale_worlds: list[WorldKey] = [
                    key
                    for key in self._latest_pose_by_world
                    if key[0] == envelope.event.node_id
                    and key[1] != envelope.event.stream_epoch
                ]
                for stale_world in stale_worlds:
                    del self._latest_pose_by_world[stale_world]
                    self._dropped_events += 1
                world_key: WorldKey = (
                    envelope.event.node_id,
                    envelope.event.stream_epoch,
                )
                if world_key in self._latest_pose_by_world:
                    self._dropped_events += 1
                self._latest_pose_by_world[world_key] = envelope
                self._latest_pose_by_world.move_to_end(world_key)
                self._condition.notify()
                return True
            if len(self._events) >= self._capacity:
                image_index: int | None = next(
                    (
                        index
                        for index, queued in enumerate(self._events)
                        if isinstance(
                            queued.event,
                            (VideoSampleEvent, DepthSampleEvent, ConfidenceSampleEvent),
                        )
                    ),
                    None,
                )
                if image_index is None:
                    self._dropped_events += 1
                    return False
                del self._events[image_index]
                self._dropped_events += 1
            self._events.append(envelope)
            self._condition.notify()
            return True

    def get(self, timeout: float) -> LoggingEnvelope | None:
        """Return the next event, or None after the timeout expires."""
        deadline: float = monotonic() + timeout
        with self._condition:
            while not self._events and not self._latest_pose_by_world:
                remaining: float = deadline - monotonic()
                if remaining <= 0.0:
                    return None
                self._condition.wait(timeout=remaining)
            if self._latest_pose_by_world:
                pose_item: tuple[WorldKey, LoggingEnvelope] = (
                    self._latest_pose_by_world.popitem(last=False)
                )
                return pose_item[1]
            return self._events.popleft()


@dataclass(frozen=True, slots=True)
class ReplaySnapshot:
    """Complete late-join ARKit state for one node and epoch."""

    epoch: int
    """Capture epoch owning the node-local ARKit world."""
    time_seconds: float
    """Latest logged node time at which the snapshot must be replayed."""
    translation: tuple[float, float, float]
    """Latest camera translation in the node-local world."""
    quaternion_xyzw: tuple[float, float, float, float]
    """Latest camera rotation in xyzw order."""
    pinhole: tuple[float, float, float, float, int, int]
    """Latest exact fx, fy, cx, cy, width, and height."""
    trajectory: tuple[tuple[float, float, float], ...]
    """Current bounded camera trajectory strip."""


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
    """Log H.264 samples and expose their serialized RRD bytes."""

    recording: RecordingSink
    """Recording receiving video and status archetypes."""
    stream: BinarySink
    """In-memory binary sink used by the embedded viewer."""
    _lock: LockType
    """Lock serializing the ingest producer and viewer consumer."""
    _base_timestamp_ns_by_node: dict[str, int] = field(default_factory=dict)
    """First source timestamp for each node, retained across epoch changes."""
    _latest_time_seconds: float = 0.0
    """Latest normalized video timeline position in seconds."""
    trajectory_capacity: int = TRAJECTORY_CAPACITY
    """Maximum camera positions retained in the visible trajectory."""
    _world_logged_by_node: set[str] = field(default_factory=set)
    """Nodes whose static right-handed Y-up coordinates were logged."""
    _last_calibration_by_world: dict[WorldKey, CalibrationKey] = field(
        default_factory=dict
    )
    """Last rounded pinhole calibration for every node-local ARKit world."""
    _trajectory_by_world: dict[WorldKey, deque[tuple[float, float, float]]] = field(
        default_factory=dict
    )
    """Bounded camera positions for each node-local ARKit world."""
    _trajectory_pose_count_by_world: dict[WorldKey, int] = field(default_factory=dict)
    """Pose sample counts for trajectory log cadence per world."""
    _replay_by_node: dict[str, ReplaySnapshot] = field(default_factory=dict)
    """Complete current ARKit replay state, isolated by node."""
    _mode_by_node: dict[str, tuple[str, int, str]] = field(default_factory=dict)
    """Latest session, epoch, and camera mode observed for each node."""
    _blueprint_camera_by_node: dict[str, str] = field(default_factory=dict)
    """Camera mode whose layout blueprint was last sent for each node."""
    _latest_time_seconds_by_node: dict[str, float] = field(default_factory=dict)
    """Latest normalized logged time for each node."""
    _confidence_annotations_logged: set[str] = field(default_factory=set)
    """Confidence entity paths with static low/medium/high annotations."""
    _calibrations_by_stream: dict[tuple[str, str, int, str], CalibrationEvent] = field(default_factory=dict)
    """Epoch-scoped camera calibration for late-joining viewers."""
    _logged_calibrations_by_stream: dict[
        tuple[str, str, int, str], CalibrationEvent
    ] = field(default_factory=dict)
    """Last temporal calibration emitted for each exact epoch stream."""

    def __post_init__(self) -> None:
        """Initialize capacity-dependent trajectory storage."""
        if self.trajectory_capacity <= 0:
            raise ValueError("trajectory_capacity must be positive")

    @classmethod
    def create(cls, application_id: str) -> Self:
        """Create a recording backed by a readable binary stream.

        Args:
            application_id: Rerun application identifier.

        Returns:
            Ready-to-use video logger.
        """
        recording_id: str = uuid4().hex
        recording: rr.RecordingStream = rr.RecordingStream(
            application_id=application_id,
            recording_id=recording_id,
        )
        stream: BinaryStream = recording.binary_stream()
        return cls(
            recording=recording,
            stream=stream,
            _lock=Lock(),
        )

    def log_sample(self, sample: VideoSampleEvent) -> None:
        """Log one H.264 access unit at its normalized presentation time.

        Args:
            sample: Ingest sample containing Annex-B H.264 bytes.
        """
        self.log_video(sample, camera="ultrawide")

    def log_video(self, sample: VideoSampleEvent, *, camera: str) -> None:
        """Log one video sample immediately to its node-and-mode entity."""
        stream_camera: str = sample.stream_id.removeprefix("video/")
        entity_path: str = (
            f"{sample.node_id}/world/camera/pinhole/video"
            if camera == "arkit-rgb"
            else f"video/{sample.node_id}/{stream_camera}"
        )
        with self._lock:
            relative_seconds: float = self._set_time(sample)
            calibration_key: tuple[str, str, int, str] = (
                sample.node_id, sample.session_id, sample.stream_epoch, sample.stream_id,
            )
            calibration: CalibrationEvent | None = self._calibrations_by_stream.get(calibration_key)
            if (
                calibration is not None
                and self._logged_calibrations_by_stream.get(calibration_key) != calibration
            ):
                self._log_stream_calibration(calibration)
                self._logged_calibrations_by_stream[calibration_key] = calibration
            self._record_mode(sample, camera)
            self._log_video(sample, entity_path)
            snapshot: ReplaySnapshot | None = self._replay_by_node.get(sample.node_id)
            if snapshot is not None and snapshot.epoch == sample.stream_epoch:
                self._replay_by_node[sample.node_id] = ReplaySnapshot(
                    epoch=snapshot.epoch,
                    time_seconds=relative_seconds,
                    translation=snapshot.translation,
                    quaternion_xyzw=snapshot.quaternion_xyzw,
                    pinhole=snapshot.pinhole,
                    trajectory=snapshot.trajectory,
                )

    def on_calibration(self, calibration: CalibrationEvent) -> None:
        """Cache one epoch calibration and log it only in its active epoch."""
        with self._lock:
            calibration_key: tuple[str, str, int, str] = (
                calibration.node_id,
                calibration.session_id,
                calibration.stream_epoch,
                calibration.stream_id,
            )
            self._calibrations_by_stream[calibration_key] = calibration
            mode: tuple[str, int, str] | None = self._mode_by_node.get(calibration.node_id)
            if (
                mode is not None
                and mode[:2] == (calibration.session_id, calibration.stream_epoch)
                and self._logged_calibrations_by_stream.get(calibration_key) != calibration
            ):
                self._log_stream_calibration(calibration)
                self._logged_calibrations_by_stream[calibration_key] = calibration

    def _log_stream_calibration(self, calibration: CalibrationEvent) -> None:
        """Map epoch calibration to one sibling video entity.

        The camera entities remain siblings (``video/<node>/<camera>``) so
        their 2D views have stable, simple origins. Rerun's explicit
        ``parent_frame``/``child_frame`` transform graph connects the child
        entity to its sibling parent without nesting either entity path.
        ``parent_from_camera`` is logged as ``ParentFromChild`` verbatim.
        """
        camera: str = calibration.stream_id.removeprefix("video/")
        entity_path: str = f"video/{calibration.node_id}/{camera}"
        fx: float = calibration.intrinsics_fx_fy_cx_cy[0]
        fy: float = calibration.intrinsics_fx_fy_cx_cy[1]
        cx: float = calibration.intrinsics_fx_fy_cx_cy[2]
        cy: float = calibration.intrinsics_fx_fy_cx_cy[3]
        width: int = calibration.resolution_wh[0]
        height: int = calibration.resolution_wh[1]
        self.recording.log(
            entity_path,
            rr.Pinhole(
                image_from_camera=[
                    [fx, 0.0, cx],
                    [0.0, fy, cy],
                    [0.0, 0.0, 1.0],
                ],
                resolution=[width, height],
                camera_xyz=rr.ViewCoordinates.RUB,
                image_plane_distance=0.3,
            ),
        )
        if calibration.parent_stream_id and len(calibration.parent_from_camera) == 16:
            parent_camera: str = calibration.parent_stream_id.removeprefix("video/")
            parent_path: str = f"video/{calibration.node_id}/{parent_camera}"
            matrix_4x4: np.ndarray = np.asarray(
                calibration.parent_from_camera,
                dtype=np.float32,
            ).reshape((4, 4), order="F")
            self.recording.log(
                entity_path,
                rr.Transform3D(
                    translation=matrix_4x4[:3, 3],
                    mat3x3=matrix_4x4[:3, :3],
                    relation=rr.TransformRelation.ParentFromChild,
                    parent_frame=parent_path,
                    child_frame=entity_path,
                ),
            )

    def log_pose(self, sample: PoseSampleEvent) -> None:
        """Log one pose sample immediately at its own source timestamp."""
        with self._lock:
            self._set_time(sample)
            self._record_mode(sample, "arkit-rgb")
            self._log_pose(sample)

    def log_imu(self, sample: ImuSampleEvent) -> None:
        """Log raw acceleration and angular velocity as scalar components."""
        with self._lock:
            self._set_time(sample)
            axis: str
            value: float
            for axis, value in zip("xyz", sample.acceleration_xyz, strict=True):
                self.recording.log(f"imu/accel/{axis}", rr.Scalars(value))
            for axis, value in zip("xyz", sample.angular_velocity_xyz, strict=True):
                self.recording.log(f"imu/gyro/{axis}", rr.Scalars(value))

    def log_depth(self, sample: DepthSampleEvent, *, associated_with_pose: bool) -> None:
        """Log a uint16 millimeter image at its associated or standalone path."""
        entity_path: str = (
            f"{sample.node_id}/world/camera/pinhole/depth"
            if associated_with_pose
            else f"depth/{sample.node_id}"
        )
        with self._lock:
            self._set_time(sample)
            depth_hw: np.ndarray = np.ndarray(
                shape=(sample.height, sample.width),
                dtype="<u2",
                buffer=sample.data,
                strides=(sample.row_stride_bytes, 2),
            )
            if sample.row_stride_bytes != sample.width * 2:
                # Padded rows are non-contiguous; copy before handing them to Rerun.
                depth_hw = depth_hw.copy()
            self.recording.log(entity_path, rr.DepthImage(depth_hw, meter=1000.0))

    def log_confidence(
        self,
        sample: ConfidenceSampleEvent,
        *,
        associated_with_depth: bool,
    ) -> None:
        """Log categorical ARKit confidence with low/medium/high annotations."""
        entity_path: str = (
            f"{sample.node_id}/world/camera/pinhole/confidence"
            if associated_with_depth
            else f"confidence/{sample.node_id}"
        )
        with self._lock:
            self._set_time(sample)
            if entity_path not in self._confidence_annotations_logged:
                self.recording.log(
                    entity_path,
                    rr.AnnotationContext([(0, "low"), (1, "medium"), (2, "high")]),
                    static=True,
                )
                self._confidence_annotations_logged.add(entity_path)
            confidence_hw: np.ndarray = np.ndarray(
                shape=(sample.height, sample.width),
                dtype=np.uint8,
                buffer=sample.data,
                strides=(sample.row_stride_bytes, 1),
            )
            if sample.row_stride_bytes != sample.width:
                # Padded rows are non-contiguous; copy before handing them to Rerun.
                confidence_hw = confidence_hw.copy()
            self.recording.log(entity_path, rr.SegmentationImage(confidence_hw))

    def log_frame(self, frame: AssociatedFrame) -> None:
        """Log one associated, video-only, or pose-only capture.

        Args:
            frame: Independently transported capture sides joined by identity.
        """
        if frame.video is None and frame.pose is None:
            raise ValueError("associated frame must contain video or pose")
        if frame.pose is not None:
            self.log_pose(frame.pose)
        if frame.video is not None:
            self.log_video(
                frame.video,
                camera="arkit-rgb" if frame.pose is not None else "ultrawide",
            )

    def _set_time(
        self,
        sample: VideoSampleEvent | PoseSampleEvent | ImuSampleEvent | DepthSampleEvent | ConfidenceSampleEvent,
    ) -> float:
        """Set the normalized per-node source-timestamp timeline."""
        base_timestamp_ns: int = self._base_timestamp_ns_by_node.setdefault(
            sample.node_id,
            sample.source_timestamp_ns,
        )
        relative_pts_ns: int = sample.source_timestamp_ns - base_timestamp_ns
        relative_seconds: float = relative_pts_ns / 1_000_000_000.0
        self._latest_time_seconds = relative_seconds
        self._latest_time_seconds_by_node[sample.node_id] = relative_seconds
        self.recording.set_time("video", duration=relative_seconds)
        return relative_seconds

    def _record_mode(
        self,
        sample: VideoSampleEvent | PoseSampleEvent,
        camera: str,
    ) -> None:
        """Track node mode and discard snapshots invalidated by transitions."""
        previous: tuple[str, int, str] | None = self._mode_by_node.get(sample.node_id)
        if camera != "arkit-rgb":
            self._replay_by_node.pop(sample.node_id, None)
        elif previous is not None and previous[:2] != (sample.session_id, sample.stream_epoch):
            self._replay_by_node.pop(sample.node_id, None)
        self._mode_by_node[sample.node_id] = (sample.session_id, sample.stream_epoch, camera)
        if self._blueprint_camera_by_node.get(sample.node_id) != camera:
            self.recording.send_blueprint(make_node_blueprint(sample.node_id, camera))
            self._blueprint_camera_by_node[sample.node_id] = camera
        # Clearing a different node on handoff remains out of scope while V2-V4
        # support one phone; per-node snapshots prevent cross-node contamination.

    def _log_video(self, sample: VideoSampleEvent, entity_path: str) -> None:
        """Log one H.264 access unit at the current time."""
        self.recording.log(
            entity_path,
            rr.VideoStream(
                codec=rr.VideoCodec.H264,
                sample=sample.payload,
                is_keyframe=sample.keyframe,
            ),
        )

    def _log_pose(self, sample: PoseSampleEvent) -> None:
        """Log one camera transform, calibration, and bounded trajectory."""
        prefix: str = f"{sample.node_id}/world"
        if sample.node_id not in self._world_logged_by_node:
            self.recording.log(
                prefix,
                rr.ViewCoordinates.RIGHT_HAND_Y_UP,
                static=True,
            )
            self._world_logged_by_node.add(sample.node_id)
        self._log_transform(prefix, sample.translation, sample.quaternion_xyzw)
        rounded_intrinsics: tuple[int, int, int, int] = tuple(
            round(value) for value in sample.intrinsics_fx_fy_cx_cy
        )
        calibration: CalibrationKey = (
            rounded_intrinsics,
            sample.resolution_wh,
        )
        world_key: WorldKey = (sample.node_id, sample.stream_epoch)
        if self._last_calibration_by_world.get(world_key) != calibration:
            fx: float = sample.intrinsics_fx_fy_cx_cy[0]
            fy: float = sample.intrinsics_fx_fy_cx_cy[1]
            cx: float = sample.intrinsics_fx_fy_cx_cy[2]
            cy: float = sample.intrinsics_fx_fy_cx_cy[3]
            width: int = sample.resolution_wh[0]
            height: int = sample.resolution_wh[1]
            self._log_pinhole(prefix, fx, fy, cx, cy, width, height)
            self._last_calibration_by_world[world_key] = calibration
        trajectory: deque[tuple[float, float, float]] = self._trajectory_by_world.setdefault(
            world_key,
            deque(maxlen=self.trajectory_capacity),
        )
        trajectory.append(sample.translation)
        pose_count: int = self._trajectory_pose_count_by_world.get(world_key, 0) + 1
        self._trajectory_pose_count_by_world[world_key] = pose_count
        should_log_trajectory: bool = (
            pose_count == 1 or pose_count % TRAJECTORY_LOG_STRIDE == 0
        )
        if should_log_trajectory:
            self._log_trajectory(prefix, tuple(trajectory))
        self._replay_by_node[sample.node_id] = ReplaySnapshot(
            epoch=sample.stream_epoch,
            time_seconds=self._latest_time_seconds_by_node[sample.node_id],
            translation=sample.translation,
            quaternion_xyzw=sample.quaternion_xyzw,
            pinhole=(*sample.intrinsics_fx_fy_cx_cy, *sample.resolution_wh),
            trajectory=tuple(trajectory),
        )

    def _log_transform(
        self,
        prefix: str,
        translation: tuple[float, float, float],
        quaternion_xyzw: tuple[float, float, float, float],
    ) -> None:
        """Log one camera transform below a node-local world prefix."""
        self.recording.log(
            f"{prefix}/camera",
            rr.Transform3D(
                translation=translation,
                quaternion=rr.Quaternion(xyzw=list(quaternion_xyzw)),
            ),
        )

    def _log_pinhole(
        self,
        prefix: str,
        fx: float,
        fy: float,
        cx: float,
        cy: float,
        width: int,
        height: int,
    ) -> None:
        """Log exact ARKit pinhole calibration at the current time."""
        self.recording.log(
            f"{prefix}/camera/pinhole",
            rr.Pinhole(
                image_from_camera=[
                    [fx, 0.0, cx],
                    [0.0, fy, cy],
                    [0.0, 0.0, 1.0],
                ],
                resolution=[width, height],
                camera_xyz=rr.ViewCoordinates.RUB,
                image_plane_distance=0.3,
            ),
        )

    def _log_trajectory(
        self,
        prefix: str,
        trajectory: tuple[tuple[float, float, float], ...],
    ) -> None:
        """Log one current bounded trajectory below a node-local world."""
        self.recording.log(
            f"{prefix}/trajectory",
            rr.LineStrips3D([list(trajectory)]),
        )

    def replay_static_state(self) -> None:
        """Re-log complete current ARKit state for every node."""
        with self._lock:
            # Blueprints ride the stream, so late-joining viewers need the
            # layout resent alongside the static state.
            for node_id, camera in sorted(self._blueprint_camera_by_node.items()):
                self.recording.send_blueprint(make_node_blueprint(node_id, camera))
            for node_id, snapshot in sorted(self._replay_by_node.items()):
                prefix: str = f"{node_id}/world"
                self.recording.set_time("video", duration=snapshot.time_seconds)
                self.recording.log(
                    prefix,
                    rr.ViewCoordinates.RIGHT_HAND_Y_UP,
                    static=True,
                )
                self._log_transform(
                    prefix,
                    snapshot.translation,
                    snapshot.quaternion_xyzw,
                )
                fx: float
                fy: float
                cx: float
                cy: float
                width: int
                height: int
                fx, fy, cx, cy, width, height = snapshot.pinhole
                self._log_pinhole(prefix, fx, fy, cx, cy, width, height)
                self._log_trajectory(prefix, snapshot.trajectory)
            for calibration in self._calibrations_by_stream.values():
                mode: tuple[str, int, str] | None = self._mode_by_node.get(calibration.node_id)
                if mode is not None and mode[:2] == (
                    calibration.session_id,
                    calibration.stream_epoch,
                ):
                    self._log_stream_calibration(calibration)

    def drain(self) -> bytes:
        """Read currently buffered RRD bytes without blocking.

        Returns:
            Buffered RRD data, or empty bytes when no data is available.
        """
        with self._lock:
            chunk: bytes | None = self.stream.read()
        return b"" if chunk is None else chunk

    def log_status(self, message: str) -> None:
        """Log a status message at the latest video timeline position.

        Args:
            message: Human-readable status text.
        """
        with self._lock:
            self.recording.set_time("video", duration=self._latest_time_seconds)
            self.recording.log("status", rr.TextLog(message))
