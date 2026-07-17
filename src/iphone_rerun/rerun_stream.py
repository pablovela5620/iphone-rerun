"""Thread-safe bridge from ingest samples to a Rerun binary stream."""

from _thread import LockType
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
import math
from threading import Condition, Lock
from time import monotonic
from typing import Any, Final, Protocol, Self, TypeAlias, assert_never, runtime_checkable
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
from iphone_rerun.streams import (
    CameraMode,
    DEPTH_LIDAR,
    POSE_MOTION,
    arkit_pinhole_entity,
    arkit_pinhole_lowres_entity,
    dual_camera_entity,
    dual_depth_entity,
    dual_pinhole_entity,
    dual_pinhole_lowres_entity,
    dual_rig_entity,
    dual_video_entity,
)

TRAJECTORY_CAPACITY: Final[int] = 2000
# Rebuilding a growing LineStrips3D is O(n) per pose; at 30 Hz, log it at 5 Hz.
TRAJECTORY_LOG_STRIDE: Final[int] = 6

WorldKey: TypeAlias = tuple[str, int]
CalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int]]
LowresCalibrationKey: TypeAlias = tuple[
    tuple[int, int, int, int], tuple[int, int], tuple[int, int]
]
RerunLogEvent: TypeAlias = (
    CalibrationEvent
    | VideoSampleEvent
    | PoseSampleEvent
    | ImuSampleEvent
    | DepthSampleEvent
    | ConfidenceSampleEvent
)
Pinhole: TypeAlias = tuple[float, float, float, float, int, int]

# The unrotated AVFoundation buffers retain the rear sensor's native axes:
# rig +X (image right) is device -Y, rig +Y (image up) is device +X, and rig
# +Z is device +Z. This sensor-native mapping was fixed against measured
# device-frame gravity from a stationary, landscape port-right bench phone.
C_DEVICE_FROM_RIG_XYZW: Final[tuple[float, float, float, float]] = (
    0.0,
    0.0,
    -(2**-0.5),
    2**-0.5,
)
# -90 degrees about +X: takes CoreMotion's Z-up xArbitraryZVertical reference
# frame into Rerun's right-handed Y-up world ((x, y, z) -> (x, z, -y)).
B_YUP_FROM_ZUP_XYZW: Final[tuple[float, float, float, float]] = (
    -(2**-0.5),
    0.0,
    0.0,
    2**-0.5,
)


def _quaternion_multiply(
    lhs_xyzw: tuple[float, float, float, float],
    rhs_xyzw: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """Compose xyzw quaternions as lhs-from-middle times middle-from-rhs."""
    lx: float = lhs_xyzw[0]
    ly: float = lhs_xyzw[1]
    lz: float = lhs_xyzw[2]
    lw: float = lhs_xyzw[3]
    rx: float = rhs_xyzw[0]
    ry: float = rhs_xyzw[1]
    rz: float = rhs_xyzw[2]
    rw: float = rhs_xyzw[3]
    return (
        lw * rx + lx * rw + ly * rz - lz * ry,
        lw * ry - lx * rz + ly * rw + lz * rx,
        lw * rz + lx * ry - ly * rx + lz * rw,
        lw * rw - lx * rx - ly * ry - lz * rz,
    )


def _motion_rig_quaternion(
    attitude_xyzw: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """Map CoreMotion reference-from-device attitude into Y-up world-from-rig."""
    if not all(math.isfinite(value) for value in attitude_xyzw):
        raise ValueError("motion attitude quaternion must be finite")
    composed_xyzw: tuple[float, float, float, float] = _quaternion_multiply(
        _quaternion_multiply(B_YUP_FROM_ZUP_XYZW, attitude_xyzw),
        C_DEVICE_FROM_RIG_XYZW,
    )
    norm: float = sum(value * value for value in composed_xyzw) ** 0.5
    if norm == 0.0:
        raise ValueError("motion attitude quaternion has zero norm")
    return (
        composed_xyzw[0] / norm,
        composed_xyzw[1] / norm,
        composed_xyzw[2] / norm,
        composed_xyzw[3] / norm,
    )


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


def _calibration_key(pinhole: Pinhole) -> CalibrationKey:
    """Return the rounded intrinsics and exact resolution dedupe key."""
    return (
        tuple(round(value) for value in pinhole[:4]),
        (pinhole[4], pinhole[5]),
    )


def _pinhole_archetype(
    fx: float,
    fy: float,
    cx: float,
    cy: float,
    width: int,
    height: int,
) -> rr.Pinhole:
    """Build the shared camera pinhole archetype."""
    return rr.Pinhole(
        image_from_camera=[
            [fx, 0.0, cx],
            [0.0, fy, cy],
            [0.0, 0.0, 1.0],
        ],
        resolution=[width, height],
        camera_xyz=rr.ViewCoordinates.RUB,
        image_plane_distance=0.3,
    )


def _scaled_pinhole(
    fx: float,
    fy: float,
    cx: float,
    cy: float,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> Pinhole:
    """Scale camera intrinsics from one image resolution to another."""
    scale_x: float = dst_w / src_w
    scale_y: float = dst_h / src_h
    return (
        fx * scale_x,
        fy * scale_y,
        cx * scale_x,
        cy * scale_y,
        dst_w,
        dst_h,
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
    recording_generation: int
    """Viewer-recording generation active when the sample entered the queue."""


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
            if isinstance(envelope.event, CalibrationEvent):
                self._events.append(envelope)
                self._condition.notify()
                return True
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

    def discard_all(self) -> int:
        """Discard all queued events and return their count."""
        with self._condition:
            discarded: int = len(self._events) + len(self._latest_pose_by_world)
            self._events.clear()
            self._latest_pose_by_world.clear()
            self._dropped_events += discarded
            return discarded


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
    lowres_pinhole: tuple[float, float, float, float, int, int] | None
    """Latest scaled fx, fy, cx, cy, depth width, and depth height."""
    trajectory: tuple[tuple[float, float, float], ...]
    """Current bounded camera trajectory strip."""


@dataclass(frozen=True, slots=True)
class MotionReplaySnapshot:
    """Latest orientation-only dual-rig state for one node and epoch."""

    epoch: int
    """Capture epoch owning the attitude."""
    time_seconds: float
    """Latest logged node time at which the attitude must be replayed."""
    quaternion_xyzw: tuple[float, float, float, float]
    """Latest mapped world-from-rig rotation in xyzw order."""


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
    application_id: str
    """Stable base used to derive mode-scoped Rerun application identifiers."""
    _recording_id: str
    """Identifier of the recording currently receiving log events."""
    _pending_bytes: bytes = b""
    """Unread tail bytes retained from recordings replaced by rotation."""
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
    _last_lowres_calibration_by_world: dict[WorldKey, LowresCalibrationKey] = field(
        default_factory=dict
    )
    """Last rounded depth-sized pinhole calibration per ARKit world."""
    _trajectory_by_world: dict[WorldKey, deque[tuple[float, float, float]]] = field(
        default_factory=dict
    )
    """Bounded camera positions for each node-local ARKit world."""
    _trajectory_pose_count_by_world: dict[WorldKey, int] = field(default_factory=dict)
    """Pose sample counts for trajectory log cadence per world."""
    _replay_by_node: dict[str, ReplaySnapshot] = field(default_factory=dict)
    """Complete current ARKit replay state, isolated by node."""
    _motion_replay_by_node: dict[str, MotionReplaySnapshot] = field(default_factory=dict)
    """Latest dual-rig attitude replay state, isolated by node."""
    _motion_coordinates_logged: bool = False
    """Whether the global dual rig root coordinate system was logged."""
    _mode_by_node: dict[str, tuple[str, int, CameraMode]] = field(default_factory=dict)
    """Latest session, epoch, and camera mode observed for each node."""
    _blueprint_camera_by_node: dict[str, tuple[CameraMode, bool]] = field(default_factory=dict)
    """Camera mode and depth-presence layout last sent for each node."""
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
    _dual_lowres_pinhole_by_node: dict[str, Pinhole] = field(default_factory=dict)
    """Latest calibrated LiDAR pinhole for dual-mode late-join replay."""
    _last_dual_depth_by_node: dict[str, DepthSampleEvent] = field(default_factory=dict)
    """Latest LiDAR map dimensions and timestamp for calibration backfill."""

    def __post_init__(self) -> None:
        """Initialize capacity-dependent trajectory storage."""
        if self.trajectory_capacity <= 0:
            raise ValueError("trajectory_capacity must be positive")

    @classmethod
    def create(cls, application_id: str) -> Self:
        """Create a recording backed by a readable binary stream.

        Args:
            application_id: Stable base for mode-scoped Rerun application identifiers.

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
            application_id=application_id,
            _recording_id=recording_id,
        )

    @property
    def recording_id(self) -> str:
        """Return the identifier of the active viewer recording."""
        with self._lock:
            return self._recording_id

    def rotate_recording(self, camera_mode: CameraMode | None = None) -> str:
        """Start a fresh viewer recording while preserving unread old bytes."""
        with self._lock:
            old_tail: bytes | None = self.stream.read(flush_timeout_sec=2.0)
            if old_tail is not None:
                self._pending_bytes += old_tail
            recording_id: str = uuid4().hex
            recording: rr.RecordingStream = rr.RecordingStream(
                application_id=_mode_application_id(self.application_id, camera_mode),
                recording_id=recording_id,
            )
            self.recording = recording
            self.stream = recording.binary_stream()
            self._recording_id = recording_id
            self._reset_recording_state()
            return recording_id

    def _reset_recording_state(self) -> None:
        """Clear state whose lifetime is scoped to one viewer recording."""
        self._base_timestamp_ns_by_node.clear()
        self._latest_time_seconds = 0.0
        self._world_logged_by_node.clear()
        self._last_calibration_by_world.clear()
        self._last_lowres_calibration_by_world.clear()
        self._trajectory_by_world.clear()
        self._trajectory_pose_count_by_world.clear()
        self._replay_by_node.clear()
        self._motion_replay_by_node.clear()
        self._motion_coordinates_logged = False
        self._mode_by_node.clear()
        self._blueprint_camera_by_node.clear()
        self._latest_time_seconds_by_node.clear()
        self._confidence_annotations_logged.clear()
        self._calibrations_by_stream.clear()
        self._logged_calibrations_by_stream.clear()
        self._dual_lowres_pinhole_by_node.clear()
        self._last_dual_depth_by_node.clear()

    def log_sample(self, sample: VideoSampleEvent) -> None:
        """Log one H.264 access unit at its normalized presentation time.

        Args:
            sample: Ingest sample containing Annex-B H.264 bytes.
        """
        self.log_video(sample, camera=CameraMode.ULTRAWIDE)

    def log_video(self, sample: VideoSampleEvent, *, camera: CameraMode) -> None:
        """Log one video sample immediately to its node-and-mode entity."""
        stream_camera: str = sample.stream_id.removeprefix("video/")
        # Video logs one level BELOW the camera entity so the calibration
        # Pinhole is an ancestor — required for the 3D rig view to project
        # the image plane (mirrors ARKitScenes' cam/pinhole/video).
        match camera:
            case CameraMode.ARKIT:
                entity_path: str = f"{arkit_pinhole_entity(sample.node_id)}/video"
            case CameraMode.DUAL | CameraMode.ULTRAWIDE:
                entity_path = dual_video_entity(sample.node_id, stream_camera)
            case _ as unreachable:
                assert_never(unreachable)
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
                self._replay_by_node[sample.node_id] = replace(
                    snapshot,
                    time_seconds=relative_seconds,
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
            if calibration.stream_id == DEPTH_LIDAR:
                sample: DepthSampleEvent | None = self._last_dual_depth_by_node.get(
                    calibration.node_id
                )
                if (
                    sample is not None
                    and (sample.session_id, sample.stream_epoch)
                    == (calibration.session_id, calibration.stream_epoch)
                ):
                    self._set_time(sample)
                    self._ensure_dual_lowres_pinhole(sample)
                return
            mode: tuple[str, int, CameraMode] | None = self._mode_by_node.get(calibration.node_id)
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
        camera_path: str = dual_camera_entity(calibration.node_id, camera)
        pinhole_path: str = dual_pinhole_entity(calibration.node_id, camera)
        fx: float = calibration.intrinsics_fx_fy_cx_cy[0]
        fy: float = calibration.intrinsics_fx_fy_cx_cy[1]
        cx: float = calibration.intrinsics_fx_fy_cx_cy[2]
        cy: float = calibration.intrinsics_fx_fy_cx_cy[3]
        width: int = calibration.resolution_wh[0]
        height: int = calibration.resolution_wh[1]
        self.recording.log(
            pinhole_path,
            _pinhole_archetype(fx, fy, cx, cy, width, height),
        )
        if calibration.parent_stream_id and len(calibration.parent_from_camera) == 16:
            parent_camera: str = calibration.parent_stream_id.removeprefix("video/")
            parent_path: str = dual_camera_entity(calibration.node_id, parent_camera)
            matrix_4x4: np.ndarray = np.asarray(
                calibration.parent_from_camera,
                dtype=np.float32,
            ).reshape((4, 4), order="F")
            self.recording.log(
                camera_path,
                rr.Transform3D(
                    translation=matrix_4x4[:3, 3],
                    mat3x3=matrix_4x4[:3, :3],
                    relation=rr.TransformRelation.ParentFromChild,
                    parent_frame=parent_path,
                    child_frame=camera_path,
                ),
            )

    def log_pose(self, sample: PoseSampleEvent) -> None:
        """Log one pose sample immediately at its own source timestamp."""
        with self._lock:
            self._set_time(sample)
            if sample.stream_id == POSE_MOTION:
                self._record_mode(sample, CameraMode.DUAL)
                self._log_motion_pose(sample)
            else:
                self._record_mode(sample, CameraMode.ARKIT)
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

    def log_depth(
        self,
        sample: DepthSampleEvent,
        *,
        associated_with_pose: bool,
        associated_pose: PoseSampleEvent | None = None,
    ) -> None:
        """Log a uint16 millimeter image at its associated or standalone path."""
        is_dual_lidar: bool = sample.stream_id == DEPTH_LIDAR
        entity_path: str = (
            dual_depth_entity(sample.node_id)
            if is_dual_lidar
            else (
                f"{arkit_pinhole_lowres_entity(sample.node_id)}/depth"
                if associated_with_pose
                else f"depth/{sample.node_id}"
            )
        )
        with self._lock:
            self._set_time(sample)
            if associated_pose is not None:
                self._ensure_lowres_pinhole(sample, associated_pose)
            if is_dual_lidar:
                self._last_dual_depth_by_node[sample.node_id] = sample
                self._upgrade_dual_depth_blueprint(sample.node_id)
                self._ensure_dual_lowres_pinhole(sample)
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

    def _ensure_dual_lowres_pinhole(self, sample: DepthSampleEvent) -> None:
        """Scale reported LiDAR reference intrinsics to one delivered depth map."""
        calibration: CalibrationEvent | None = self._calibrations_by_stream.get(
            (sample.node_id, sample.session_id, sample.stream_epoch, DEPTH_LIDAR)
        )
        if calibration is None:
            return
        fx: float
        fy: float
        cx: float
        cy: float
        fx, fy, cx, cy = calibration.intrinsics_fx_fy_cx_cy
        video_width: int = calibration.resolution_wh[0]
        video_height: int = calibration.resolution_wh[1]
        pinhole: Pinhole = _scaled_pinhole(
            fx,
            fy,
            cx,
            cy,
            video_width,
            video_height,
            sample.width,
            sample.height,
        )
        if self._dual_lowres_pinhole_by_node.get(sample.node_id) != pinhole:
            self.recording.log(
                dual_pinhole_lowres_entity(sample.node_id),
                _pinhole_archetype(*pinhole),
            )
            self._dual_lowres_pinhole_by_node[sample.node_id] = pinhole

    def _upgrade_dual_depth_blueprint(self, node_id: str) -> None:
        """Expose the LiDAR pane as soon as one admitted depth sample arrives."""
        layout: tuple[CameraMode, bool] = (CameraMode.DUAL, True)
        if self._blueprint_camera_by_node.get(node_id) != layout:
            self.recording.send_blueprint(
                make_node_blueprint(node_id, CameraMode.DUAL, has_depth=True)
            )
            self._blueprint_camera_by_node[node_id] = layout

    def log_depth_pinhole(
        self,
        sample: DepthSampleEvent,
        associated_pose: PoseSampleEvent,
    ) -> None:
        """Backfill exact-pose low-resolution intrinsics at the depth timestamp."""
        with self._lock:
            self._set_time(sample)
            self._ensure_lowres_pinhole(sample, associated_pose)

    def log_confidence(
        self,
        sample: ConfidenceSampleEvent,
        *,
        associated_with_depth: bool,
    ) -> None:
        """Log categorical ARKit confidence with low/medium/high annotations."""
        entity_path: str = (
            f"{arkit_pinhole_lowres_entity(sample.node_id)}/confidence"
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
                camera=(
                    CameraMode.ARKIT
                    if frame.pose is not None
                    else CameraMode.ULTRAWIDE
                ),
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
        camera: CameraMode,
    ) -> None:
        """Track node mode and discard snapshots invalidated by transitions."""
        previous: tuple[str, int, CameraMode] | None = self._mode_by_node.get(sample.node_id)
        match camera:
            case CameraMode.DUAL:
                self._replay_by_node.pop(sample.node_id, None)
                if previous is not None and previous[:2] != (
                    sample.session_id,
                    sample.stream_epoch,
                ):
                    self._motion_replay_by_node.pop(sample.node_id, None)
            case CameraMode.ARKIT | CameraMode.ULTRAWIDE:
                self._motion_replay_by_node.pop(sample.node_id, None)
                if previous is not None and previous[:2] != (
                    sample.session_id,
                    sample.stream_epoch,
                ):
                    self._replay_by_node.pop(sample.node_id, None)
            case _ as unreachable:
                assert_never(unreachable)
        self._mode_by_node[sample.node_id] = (sample.session_id, sample.stream_epoch, camera)
        existing: tuple[CameraMode, bool] | None = self._blueprint_camera_by_node.get(sample.node_id)
        has_depth: bool = existing[1] if existing is not None and existing[0] == camera else False
        layout: tuple[CameraMode, bool] = (camera, has_depth)
        if self._blueprint_camera_by_node.get(sample.node_id) != layout:
            self.recording.send_blueprint(
                make_node_blueprint(sample.node_id, camera, has_depth=has_depth)
            )
            self._blueprint_camera_by_node[sample.node_id] = layout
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
        if (
            sample.translation is None
            or sample.intrinsics_fx_fy_cx_cy is None
            or sample.resolution_wh is None
        ):
            raise ValueError("pose/arkit requires translation and camera intrinsics")
        previous_snapshot: ReplaySnapshot | None = self._replay_by_node.get(sample.node_id)
        prefix: str = f"{sample.node_id}/world"
        if sample.node_id not in self._world_logged_by_node:
            self.recording.log(
                prefix,
                rr.ViewCoordinates.RIGHT_HAND_Y_UP,
                static=True,
            )
            self._world_logged_by_node.add(sample.node_id)
        self._log_transform(prefix, sample.translation, sample.quaternion_xyzw)
        pinhole: Pinhole = (
            *sample.intrinsics_fx_fy_cx_cy,
            *sample.resolution_wh,
        )
        calibration: CalibrationKey = _calibration_key(pinhole)
        world_key: WorldKey = (sample.node_id, sample.stream_epoch)
        if self._last_calibration_by_world.get(world_key) != calibration:
            fx: float = sample.intrinsics_fx_fy_cx_cy[0]
            fy: float = sample.intrinsics_fx_fy_cx_cy[1]
            cx: float = sample.intrinsics_fx_fy_cx_cy[2]
            cy: float = sample.intrinsics_fx_fy_cx_cy[3]
            width: int = sample.resolution_wh[0]
            height: int = sample.resolution_wh[1]
            self._log_pinhole(sample.node_id, fx, fy, cx, cy, width, height)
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
        lowres_pinhole: tuple[float, float, float, float, int, int] | None = None
        if previous_snapshot is not None and previous_snapshot.epoch == sample.stream_epoch:
            previous_calibration: CalibrationKey = _calibration_key(previous_snapshot.pinhole)
            if previous_calibration == calibration:
                lowres_pinhole = previous_snapshot.lowres_pinhole
            self._replay_by_node[sample.node_id] = replace(
                previous_snapshot,
                time_seconds=self._latest_time_seconds_by_node[sample.node_id],
                translation=sample.translation,
                quaternion_xyzw=sample.quaternion_xyzw,
                pinhole=pinhole,
                lowres_pinhole=lowres_pinhole,
                trajectory=tuple(trajectory),
            )
        else:
            self._replay_by_node[sample.node_id] = ReplaySnapshot(
                epoch=sample.stream_epoch,
                time_seconds=self._latest_time_seconds_by_node[sample.node_id],
                translation=sample.translation,
                quaternion_xyzw=sample.quaternion_xyzw,
                pinhole=pinhole,
                lowres_pinhole=lowres_pinhole,
                trajectory=tuple(trajectory),
            )

    def _log_motion_pose(self, sample: PoseSampleEvent) -> None:
        """Log one mapped dual-rig rotation without a translation measurement."""
        rig_path: str = dual_rig_entity(sample.node_id)
        if not self._motion_coordinates_logged:
            self.recording.log(
                "video",
                rr.ViewCoordinates.RIGHT_HAND_Y_UP,
                static=True,
            )
            self._motion_coordinates_logged = True
        rig_quaternion_xyzw: tuple[float, float, float, float] = (
            _motion_rig_quaternion(sample.quaternion_xyzw)
        )
        self.recording.log(
            rig_path,
            rr.Transform3D(quaternion=rr.Quaternion(xyzw=list(rig_quaternion_xyzw))),
        )
        self._motion_replay_by_node[sample.node_id] = MotionReplaySnapshot(
            epoch=sample.stream_epoch,
            time_seconds=self._latest_time_seconds_by_node[sample.node_id],
            quaternion_xyzw=rig_quaternion_xyzw,
        )

    def _ensure_lowres_pinhole(
        self,
        sample: DepthSampleEvent,
        pose: PoseSampleEvent,
    ) -> None:
        """Log depth intrinsics derived only from the exact associated pose."""
        if (
            pose.node_id != sample.node_id
            or pose.session_id != sample.session_id
            or pose.stream_epoch != sample.stream_epoch
            or pose.capture_id != sample.capture_id
        ):
            raise ValueError("depth and pose association identities differ")
        fx: float
        fy: float
        cx: float
        cy: float
        video_width: int
        video_height: int
        fx, fy, cx, cy = pose.intrinsics_fx_fy_cx_cy
        video_width, video_height = pose.resolution_wh
        lowres_pinhole: Pinhole = _scaled_pinhole(
            fx,
            fy,
            cx,
            cy,
            video_width,
            video_height,
            sample.width,
            sample.height,
        )
        calibration: LowresCalibrationKey = (
            *_calibration_key((*pose.intrinsics_fx_fy_cx_cy, *pose.resolution_wh)),
            (sample.width, sample.height),
        )
        world_key: WorldKey = (sample.node_id, sample.stream_epoch)
        if self._last_lowres_calibration_by_world.get(world_key) != calibration:
            self._log_lowres_pinhole(sample.node_id, lowres_pinhole)
            self._last_lowres_calibration_by_world[world_key] = calibration
        snapshot: ReplaySnapshot | None = self._replay_by_node.get(sample.node_id)
        if snapshot is not None and snapshot.epoch == sample.stream_epoch:
            self._replay_by_node[sample.node_id] = replace(
                snapshot,
                lowres_pinhole=lowres_pinhole,
            )

    def _log_lowres_pinhole(
        self,
        node_id: str,
        pinhole: tuple[float, float, float, float, int, int],
    ) -> None:
        """Log one depth-resolution camera pinhole below the posed camera."""
        fx: float
        fy: float
        cx: float
        cy: float
        width: int
        height: int
        fx, fy, cx, cy, width, height = pinhole
        self.recording.log(
            arkit_pinhole_lowres_entity(node_id),
            _pinhole_archetype(fx, fy, cx, cy, width, height),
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
        node_id: str,
        fx: float,
        fy: float,
        cx: float,
        cy: float,
        width: int,
        height: int,
    ) -> None:
        """Log exact ARKit pinhole calibration at the current time."""
        self.recording.log(
            arkit_pinhole_entity(node_id),
            _pinhole_archetype(fx, fy, cx, cy, width, height),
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
            for node_id, layout in sorted(self._blueprint_camera_by_node.items()):
                camera: CameraMode = layout[0]
                has_depth: bool = layout[1]
                self.recording.send_blueprint(
                    make_node_blueprint(node_id, camera, has_depth=has_depth)
                )
            for node_id, pinhole in sorted(self._dual_lowres_pinhole_by_node.items()):
                self.recording.log(
                    dual_pinhole_lowres_entity(node_id),
                    _pinhole_archetype(*pinhole),
                )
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
                self._log_pinhole(node_id, fx, fy, cx, cy, width, height)
                if snapshot.lowres_pinhole is not None:
                    self._log_lowres_pinhole(node_id, snapshot.lowres_pinhole)
                self._log_trajectory(prefix, snapshot.trajectory)
            if self._motion_coordinates_logged:
                self.recording.log(
                    "video",
                    rr.ViewCoordinates.RIGHT_HAND_Y_UP,
                    static=True,
                )
            for node_id, snapshot in sorted(self._motion_replay_by_node.items()):
                rig_path: str = dual_rig_entity(node_id)
                self.recording.set_time("video", duration=snapshot.time_seconds)
                self.recording.log(
                    rig_path,
                    rr.Transform3D(
                        quaternion=rr.Quaternion(xyzw=list(snapshot.quaternion_xyzw))
                    ),
                )
            for calibration in self._calibrations_by_stream.values():
                if not calibration.stream_id.startswith("video/"):
                    continue
                mode: tuple[str, int, CameraMode] | None = self._mode_by_node.get(calibration.node_id)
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
            chunk: bytes | None = self.stream.read(flush_timeout_sec=2.0)
            pending: bytes = self._pending_bytes
            self._pending_bytes = b""
        return pending + (b"" if chunk is None else chunk)

    def log_status(self, message: str) -> None:
        """Log a status message at the latest video timeline position.

        Args:
            message: Human-readable status text.
        """
        with self._lock:
            self.recording.set_time("video", duration=self._latest_time_seconds)
            self.recording.log("status", rr.TextLog(message))
