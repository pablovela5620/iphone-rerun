"""Recording-scoped iPhone identities backed by the canonical simplecv rig model."""

from dataclasses import dataclass, field, replace
from typing import Final

import numpy as np
from simplecv.camera_parameters import PinholeParameters
from simplecv.rig import INDEX_WIDTH, CameraSensor, Rig, RigCalibration, RigPoseStream, SensorKind, entity_id

from iphone_rerun.camera_geometry import quaternion_rotation_matrix
from iphone_rerun.streams import CameraMode

RIG_SCHEMA_VERSION: Final[str] = "iphone-rerun-rig:v1"

__all__: list[str] = [
    "INDEX_WIDTH",
    "CameraSensor",
    "RIG_SCHEMA_VERSION",
    "Rig",
    "RigCalibration",
    "RigDescriptor",
    "RigPoseStream",
    "RigRegistry",
    "SensorKind",
    "camera_count",
    "entity_id",
]


def camera_count(mode: CameraMode | str) -> int:
    """Return the number of RGB cameras represented by one capture mode."""
    return 2 if mode == CameraMode.DUAL else 1


@dataclass(frozen=True, slots=True)
class RigDescriptor:
    """One recording-local rig index with stable phone identity metadata."""

    node_id: str
    """Stable phone identity stored in metadata, never encoded in the rig index."""
    index: int
    """Join-order index within the current Rerun recording."""
    mode: CameraMode | str
    """Active capture mode represented by this rig."""
    rig: Rig
    """Canonical simplecv rig surface used by calibration and pose logging."""

    @property
    def entity_id(self) -> str:
        """Return the zero-padded rig entity identifier."""
        return entity_id("rig", self.index)

    @property
    def path(self) -> str:
        """Return the rig root below the shared world."""
        return f"world/{self.entity_id}"


@dataclass(slots=True)
class RigRegistry:
    """Assign recording-local rig indices in explicit node join order."""

    _by_node: dict[str, RigDescriptor] = field(default_factory=dict)
    """Descriptors keyed by stable node identity in insertion order."""

    def register(self, node_id: str, mode: CameraMode | str) -> tuple[RigDescriptor, bool]:
        """Register or update a node, returning its descriptor and change flag."""
        descriptor: RigDescriptor | None = self._by_node.get(node_id)
        if descriptor is None:
            index: int = len(self._by_node)
            descriptor = RigDescriptor(
                node_id=node_id,
                index=index,
                mode=mode,
                rig=Rig(index=index, calibration=RigCalibration(reference_index=0)),
            )
            self._by_node[node_id] = descriptor
            return descriptor, True
        if descriptor.mode != mode:
            descriptor.rig.calibration = RigCalibration(reference_index=0)
            descriptor.rig.pose_stream = None
            descriptor = replace(descriptor, mode=mode)
            self._by_node[node_id] = descriptor
            return descriptor, True
        return descriptor, False

    def descriptor(self, node_id: str) -> RigDescriptor:
        """Return one registered node descriptor.

        Raises:
            KeyError: If the node has not joined the current recording.
        """
        return self._by_node[node_id]

    def set_camera(self, node_id: str, index: int, name: str, pinhole: PinholeParameters) -> CameraSensor:
        """Insert or replace one canonical camera calibration on a registered rig."""
        descriptor: RigDescriptor = self.descriptor(node_id)
        kind: SensorKind = "rgb"
        camera: CameraSensor = CameraSensor(index=index, name=name, kind=kind, pinhole=pinhole)
        cameras_by_index: dict[int, CameraSensor] = {
            existing.index: existing for existing in descriptor.rig.calibration.cameras
        }
        cameras_by_index[index] = camera
        descriptor.rig.calibration.cameras = [cameras_by_index[key] for key in sorted(cameras_by_index)]
        return camera

    def set_pose(
        self,
        node_id: str,
        translation_xyz: tuple[float, float, float],
        quaternion_xyzw: tuple[float, float, float, float],
    ) -> RigPoseStream:
        """Store the latest live pose in a bounded one-sample canonical pose stream."""
        descriptor: RigDescriptor = self.descriptor(node_id)
        pose_stream: RigPoseStream = RigPoseStream(
            world_t_rig=np.asarray([translation_xyz], dtype=np.float64),
            world_R_rig=np.asarray([quaternion_rotation_matrix(quaternion_xyzw)], dtype=np.float64),
        )
        descriptor.rig.pose_stream = pose_stream
        return pose_stream

    def set_pose_matrix(self, node_id: str, world_T_rig: np.ndarray) -> RigPoseStream:
        """Store one canonical pose from a composed world-from-rig matrix."""
        transform: np.ndarray = np.asarray(world_T_rig, dtype=np.float64)
        if transform.shape != (4, 4) or not np.isfinite(transform).all():
            raise ValueError("world_T_rig must be a finite 4x4 transform")
        descriptor: RigDescriptor = self.descriptor(node_id)
        pose_stream: RigPoseStream = RigPoseStream(
            world_t_rig=transform[None, :3, 3].copy(),
            world_R_rig=transform[None, :3, :3].copy(),
        )
        descriptor.rig.pose_stream = pose_stream
        return pose_stream

    def clear(self) -> None:
        """Discard every recording-scoped index."""
        self._by_node.clear()

    def descriptors(self) -> tuple[RigDescriptor, ...]:
        """Return descriptors in join order."""
        return tuple(self._by_node.values())
