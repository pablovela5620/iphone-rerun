"""ARKit world, trajectory, depth geometry, and replay logging."""

from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Final

import numpy as np
import rerun as rr

from iphone_rerun.camera_geometry import (
    CalibrationKey,
    LowresCalibrationKey,
    Pinhole,
    WorldKey,
    calibration_key,
    pinhole_archetype,
    pinhole_parameters,
    quaternion_rotation_matrix,
    scaled_pinhole,
)
from iphone_rerun.samples import ArkitPoseEvent, ConfidenceSampleEvent, DepthSampleEvent
from iphone_rerun.rig_schema import RigRegistry
from iphone_rerun.streams import arkit_pinhole_entity, arkit_pinhole_lowres_entity

TRAJECTORY_LOG_STRIDE: Final[int] = 6


@dataclass(frozen=True, slots=True)
class ReplaySnapshot:
    """Complete late-join ARKit state for one node and epoch."""

    epoch: int
    """Capture epoch owning the node-local ARKit world."""
    time_seconds: float
    """Latest logged node time at which the snapshot must be replayed."""
    vioworld_T_rig: np.ndarray
    """Latest raw ARKit VIO world-from-rig pose."""
    world_T_rig: np.ndarray
    """Latest pose after applying a frozen board-world anchor, when present."""
    pinhole: Pinhole
    """Latest exact camera pinhole."""
    lowres_pinhole: Pinhole | None
    """Latest depth-resolution camera pinhole."""
    trajectory: tuple[tuple[float, float, float], ...]
    """Current bounded camera trajectory strip."""


@dataclass(slots=True)
class ArkitNodeLogger:
    """Own all per-recording ARKit state.

    The facade invokes every method while holding its single recording lock.
    """

    recording: Any
    """Recording receiving ARKit archetypes."""
    trajectory_capacity: int
    """Maximum positions retained per node-local world."""
    rigs: RigRegistry
    """Recording-local node-to-rig path mapping."""
    _last_calibration_by_world: dict[WorldKey, CalibrationKey] = field(default_factory=dict)
    """Last full-resolution calibration per world."""
    _last_lowres_calibration_by_world: dict[WorldKey, LowresCalibrationKey] = field(default_factory=dict)
    """Last depth-resolution calibration per world."""
    _trajectory_by_world: dict[WorldKey, deque[tuple[float, float, float]]] = field(default_factory=dict)
    """Bounded camera positions per world."""
    _trajectory_pose_count_by_world: dict[WorldKey, int] = field(default_factory=dict)
    """Pose count controlling trajectory log cadence."""
    replay_by_node: dict[str, ReplaySnapshot] = field(default_factory=dict)
    """Complete current replay state per node."""
    _confidence_annotations_logged: set[str] = field(default_factory=set)
    """Confidence paths with static annotations already logged."""
    _color_by_node: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    """Viewer identity accent color per node."""
    _anchor_by_node: dict[str, np.ndarray] = field(default_factory=dict)
    """Frozen board-world-from-VIO-world transforms per ARKit node."""

    def __post_init__(self) -> None:
        """Validate capacity."""
        if self.trajectory_capacity <= 0:
            raise ValueError("trajectory_capacity must be positive")

    def reset(self, recording: Any) -> None:
        """Reset recording-scoped state and switch the recording sink."""
        self.recording = recording
        self._last_calibration_by_world.clear()
        self._last_lowres_calibration_by_world.clear()
        self._trajectory_by_world.clear()
        self._trajectory_pose_count_by_world.clear()
        self.replay_by_node.clear()
        self._confidence_annotations_logged.clear()
        self._color_by_node.clear()
        self._anchor_by_node.clear()

    def set_node_color(self, node_id: str, color_rgb: tuple[int, int, int]) -> None:
        """Set the viewer identity accent used for one node's trajectory."""
        self._color_by_node[node_id] = color_rgb

    def clear_replay(self, node_id: str) -> None:
        """Discard replay state invalidated by a mode or run transition."""
        self.replay_by_node.pop(node_id, None)

    def reset_run(self, node_id: str) -> None:
        """Discard every ARKit state value owned by a superseded node run."""
        self.replay_by_node.pop(node_id, None)
        self._anchor_by_node.pop(node_id, None)
        self._last_calibration_by_world = {
            key: value for key, value in self._last_calibration_by_world.items() if key[0] != node_id
        }
        self._last_lowres_calibration_by_world = {
            key: value for key, value in self._last_lowres_calibration_by_world.items() if key[0] != node_id
        }
        self._trajectory_by_world = {
            key: value for key, value in self._trajectory_by_world.items() if key[0] != node_id
        }
        self._trajectory_pose_count_by_world = {
            key: value for key, value in self._trajectory_pose_count_by_world.items() if key[0] != node_id
        }

    def update_replay_time(self, node_id: str, stream_epoch: int, time_seconds: float) -> None:
        """Advance a current snapshot to the time of a matching video sample."""
        snapshot: ReplaySnapshot | None = self.replay_by_node.get(node_id)
        if snapshot is not None and snapshot.epoch == stream_epoch:
            self.replay_by_node[node_id] = replace(snapshot, time_seconds=time_seconds)

    def log_pose(self, sample: ArkitPoseEvent, time_seconds: float) -> None:
        """Log one camera transform, calibration, and bounded trajectory."""
        previous_snapshot: ReplaySnapshot | None = self.replay_by_node.get(sample.node_id)
        rig_id: str = self.rigs.descriptor(sample.node_id).entity_id
        prefix: str = f"world/{rig_id}"
        vioworld_T_rig: np.ndarray = np.eye(4, dtype=np.float64)
        vioworld_T_rig[:3, :3] = quaternion_rotation_matrix(sample.quaternion_xyzw)
        vioworld_T_rig[:3, 3] = sample.translation
        anchor: np.ndarray | None = self._anchor_by_node.get(sample.node_id)
        world_T_rig: np.ndarray = vioworld_T_rig if anchor is None else anchor @ vioworld_T_rig
        if anchor is None:
            self._log_transform(prefix, sample.translation, sample.quaternion_xyzw)
        else:
            self._log_transform_matrix(prefix, world_T_rig)
        pinhole: Pinhole = pinhole_parameters(
            "arkit",
            *sample.intrinsics_fx_fy_cx_cy,
            *sample.resolution_wh,
        )
        self.rigs.set_camera(sample.node_id, 0, "arkit", pinhole)
        self.rigs.set_pose_matrix(sample.node_id, world_T_rig)
        calibration: CalibrationKey = calibration_key(pinhole)
        world_key: WorldKey = (sample.node_id, sample.stream_epoch)
        if self._last_calibration_by_world.get(world_key) != calibration:
            self.recording.log(arkit_pinhole_entity(rig_id), pinhole_archetype(pinhole))
            self._last_calibration_by_world[world_key] = calibration
        trajectory: deque[tuple[float, float, float]] = self._trajectory_by_world.setdefault(
            world_key, deque(maxlen=self.trajectory_capacity)
        )
        trajectory.append(tuple(float(value) for value in world_T_rig[:3, 3]))
        pose_count: int = self._trajectory_pose_count_by_world.get(world_key, 0) + 1
        self._trajectory_pose_count_by_world[world_key] = pose_count
        if pose_count == 1 or pose_count % TRAJECTORY_LOG_STRIDE == 0:
            self._log_trajectory(prefix, tuple(trajectory))
        lowres_pinhole: Pinhole | None = None
        if previous_snapshot is not None and previous_snapshot.epoch == sample.stream_epoch:
            if calibration_key(previous_snapshot.pinhole) == calibration:
                lowres_pinhole = previous_snapshot.lowres_pinhole
        self.replay_by_node[sample.node_id] = ReplaySnapshot(
            epoch=sample.stream_epoch,
            time_seconds=time_seconds,
            vioworld_T_rig=vioworld_T_rig,
            world_T_rig=world_T_rig,
            pinhole=pinhole,
            lowres_pinhole=lowres_pinhole,
            trajectory=tuple(trajectory),
        )

    def freeze_alignment(
        self,
        node_id: str,
        world_T_vioworld: np.ndarray,
        world_T_rig_at_freeze: np.ndarray,
        time_seconds: float,
    ) -> None:
        """Freeze one ARKit anchor and rebase at the exact paired pose time."""
        anchor: np.ndarray = np.asarray(world_T_vioworld, dtype=np.float64).copy()
        self._anchor_by_node[node_id] = anchor
        snapshot: ReplaySnapshot | None = self.replay_by_node.get(node_id)
        if snapshot is None:
            return
        world_T_rig: np.ndarray = np.asarray(world_T_rig_at_freeze, dtype=np.float64).copy()
        rig_id: str = self.rigs.descriptor(node_id).entity_id
        prefix: str = f"world/{rig_id}"
        self._log_transform_matrix(prefix, world_T_rig)
        world_position: tuple[float, float, float] = tuple(
            float(value) for value in world_T_rig[:3, 3]
        )
        world_key: WorldKey = (node_id, snapshot.epoch)
        self._trajectory_by_world[world_key] = deque([world_position], maxlen=self.trajectory_capacity)
        self._trajectory_pose_count_by_world[world_key] = 1
        self._log_trajectory(prefix, (world_position,))
        self.replay_by_node[node_id] = replace(
            snapshot,
            time_seconds=time_seconds,
            world_T_rig=world_T_rig,
            trajectory=(world_position,),
        )
        self.rigs.set_pose_matrix(node_id, world_T_rig)

    def ensure_lowres_pinhole(self, sample: DepthSampleEvent, pose: ArkitPoseEvent) -> None:
        """Log depth intrinsics derived only from the exact associated pose."""
        if (
            pose.node_id != sample.node_id
            or pose.session_id != sample.session_id
            or pose.stream_epoch != sample.stream_epoch
            or pose.capture_id != sample.capture_id
        ):
            raise ValueError("depth and pose association identities differ")
        source_pinhole: Pinhole = pinhole_parameters(
            "arkit",
            *pose.intrinsics_fx_fy_cx_cy,
            *pose.resolution_wh,
        )
        dedupe_value: LowresCalibrationKey = (*calibration_key(source_pinhole), (sample.width, sample.height))
        world_key: WorldKey = (sample.node_id, sample.stream_epoch)
        lowres_pinhole: Pinhole = scaled_pinhole(source_pinhole, sample.width, sample.height)
        if self._last_lowres_calibration_by_world.get(world_key) != dedupe_value:
            rig_id: str = self.rigs.descriptor(sample.node_id).entity_id
            self.recording.log(arkit_pinhole_lowres_entity(rig_id), pinhole_archetype(lowres_pinhole))
            self._last_lowres_calibration_by_world[world_key] = dedupe_value
        snapshot: ReplaySnapshot | None = self.replay_by_node.get(sample.node_id)
        if snapshot is not None and snapshot.epoch == sample.stream_epoch:
            self.replay_by_node[sample.node_id] = replace(snapshot, lowres_pinhole=lowres_pinhole)

    def log_confidence(self, sample: ConfidenceSampleEvent, associated_with_depth: bool) -> None:
        """Log categorical ARKit confidence with static annotations."""
        entity_path: str = (
            f"{arkit_pinhole_lowres_entity(self.rigs.descriptor(sample.node_id).entity_id)}/confidence"
            if associated_with_depth
            else f"confidence/{sample.node_id}"
        )
        if entity_path not in self._confidence_annotations_logged:
            self.recording.log(entity_path, rr.AnnotationContext([(0, "low"), (1, "medium"), (2, "high")]), static=True)
            self._confidence_annotations_logged.add(entity_path)
        confidence_hw: np.ndarray = np.ndarray(
            shape=(sample.height, sample.width), dtype=np.uint8, buffer=sample.data, strides=(sample.row_stride_bytes, 1)
        )
        if sample.row_stride_bytes != sample.width:
            confidence_hw = confidence_hw.copy()
        self.recording.log(entity_path, rr.SegmentationImage(confidence_hw))

    def replay_static_state(self) -> None:
        """Re-log complete current ARKit state for every node."""
        for node_id, snapshot in sorted(self.replay_by_node.items()):
            rig_id: str = self.rigs.descriptor(node_id).entity_id
            prefix: str = f"world/{rig_id}"
            self.recording.set_time("video", duration=snapshot.time_seconds)
            self._log_transform_matrix(prefix, snapshot.world_T_rig)
            self.recording.log(arkit_pinhole_entity(rig_id), pinhole_archetype(snapshot.pinhole))
            if snapshot.lowres_pinhole is not None:
                self.recording.log(arkit_pinhole_lowres_entity(rig_id), pinhole_archetype(snapshot.lowres_pinhole))
            self._log_trajectory(prefix, snapshot.trajectory)

    def _log_transform(
        self, prefix: str, translation: tuple[float, float, float], quaternion_xyzw: tuple[float, float, float, float]
    ) -> None:
        """Log one camera transform below a node-local world prefix."""
        self.recording.log(
            prefix,
            rr.Transform3D(translation=translation, quaternion=rr.Quaternion(xyzw=list(quaternion_xyzw))),
        )

    def _log_transform_matrix(self, prefix: str, world_T_rig: np.ndarray) -> None:
        """Log one composed world-from-rig matrix."""
        self.recording.log(
            prefix,
            rr.Transform3D(
                translation=world_T_rig[:3, 3],
                mat3x3=world_T_rig[:3, :3],
            ),
        )

    def _log_trajectory(self, prefix: str, trajectory: tuple[tuple[float, float, float], ...]) -> None:
        """Log one current bounded trajectory below a node-local world."""
        node_id: str = next(
            descriptor.node_id for descriptor in self.rigs.descriptors() if descriptor.path == prefix
        )
        color_rgb: tuple[int, int, int] | None = self._color_by_node.get(node_id)
        self.recording.log(
            f"{prefix}/trajectory",
            rr.LineStrips3D([list(trajectory)], colors=None if color_rgb is None else [color_rgb]),
        )
