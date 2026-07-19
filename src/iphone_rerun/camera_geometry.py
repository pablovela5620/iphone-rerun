"""Pure camera geometry and typed logging keys."""

from dataclasses import dataclass
import math
from typing import Final, TypeAlias

import numpy as np
import rerun as rr
from simplecv.camera_parameters import Extrinsics, Intrinsics, PinholeParameters, rescale_intri
from simplecv.rerun_custom_types import PinholeWithDistortion
from simplecv.rig import identity_extrinsics

from iphone_rerun.streams import CameraMode

CalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int]]
LowresCalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int], tuple[int, int]]
Pinhole: TypeAlias = PinholeParameters
WorldKey: TypeAlias = tuple[str, int]

@dataclass(frozen=True, slots=True)
class StreamKey:
    """Identity of one stream within a capture run."""

    node_id: str
    """Node producing the stream."""
    session_id: str
    """Capture session containing the stream."""
    stream_epoch: int
    """Epoch within the capture session."""
    control_generation: int
    """Control connection generation owning the stream."""
    stream_id: str
    """Protocol stream identifier."""


@dataclass(frozen=True, slots=True)
class RunIdentity:
    """Identity of one continuous node capture run."""

    session_id: str
    """Coordinator session owning the run."""
    control_generation: int
    """Control connection generation owning the run."""
    stream_epoch: int
    """Capture epoch within the session and connection."""


@dataclass(frozen=True, slots=True)
class NodeMode:
    """Latest capture run and camera mode observed for one node."""

    session_id: str
    """Capture session containing the mode."""
    stream_epoch: int
    """Epoch within the capture session."""
    control_generation: int
    """Control connection generation owning the mode."""
    camera: CameraMode | str
    """Active camera mode."""

    def matches_run(self, session_id: str, control_generation: int, stream_epoch: int) -> bool:
        """Return whether the supplied identity names this exact run."""
        return (
            self.session_id == session_id
            and self.control_generation == control_generation
            and self.stream_epoch == stream_epoch
        )


@dataclass(frozen=True, slots=True)
class BlueprintLayout:
    """Current viewer layout requirements for one node."""

    node_id: str
    """Node whose entities are represented by the layout."""
    rig_id: str
    """Recording-local rig entity identifier."""
    camera: CameraMode | str
    """Camera mode represented by the layout."""
    has_depth: bool
    """Whether the layout includes a depth pane."""


def quaternion_rotation_matrix(quaternion_xyzw: tuple[float, float, float, float]) -> np.ndarray:
    """Return a normalized 3x3 rotation matrix for an xyzw quaternion."""
    x: float = quaternion_xyzw[0]
    y: float = quaternion_xyzw[1]
    z: float = quaternion_xyzw[2]
    w: float = quaternion_xyzw[3]
    norm: float = math.sqrt(x * x + y * y + z * z + w * w)
    if not math.isfinite(norm) or norm == 0.0:
        raise ValueError("pose quaternion must be finite and non-zero")
    x /= norm
    y /= norm
    z /= norm
    w /= norm
    return np.asarray(
        [
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)],
            [2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
            [2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def pose_matrix(
    translation: tuple[float, float, float],
    quaternion_xyzw: tuple[float, float, float, float],
) -> np.ndarray:
    """Return a world-from-pose 4x4 matrix from translation and xyzw rotation."""
    transform_4x4: np.ndarray = np.eye(4, dtype=np.float64)
    transform_4x4[:3, :3] = quaternion_rotation_matrix(quaternion_xyzw)
    transform_4x4[:3, 3] = translation
    return transform_4x4


def gravity_alignment_rotation(up_world: np.ndarray) -> np.ndarray:
    """Return the minimal rotation mapping a measured up direction onto +Y.

    The AprilTag board defines the world axes from its printed grid, which says
    nothing about gravity — a sideways-mounted or leaning board tips the whole
    (correct) scene over in the viewer. ARKit's VIO world is gravity-aligned,
    so its +Y expressed in board coordinates is true physical up.
    """
    up: np.ndarray = np.asarray(up_world, dtype=np.float64)
    norm: float = float(np.linalg.norm(up))
    if not np.isfinite(norm) or norm <= 0.0:
        raise ValueError("up_world must be a finite nonzero vector")
    up = up / norm
    target: np.ndarray = np.asarray([0.0, 1.0, 0.0], dtype=np.float64)
    axis: np.ndarray = np.cross(up, target)
    sine: float = float(np.linalg.norm(axis))
    cosine: float = float(up @ target)
    if sine < 1e-9:
        return np.eye(3) if cosine > 0.0 else np.diag([1.0, -1.0, -1.0])
    skew: np.ndarray = np.asarray(
        [[0.0, -axis[2], axis[1]], [axis[2], 0.0, -axis[0]], [-axis[1], axis[0], 0.0]],
        dtype=np.float64,
    )
    return np.eye(3) + skew + skew @ skew * ((1.0 - cosine) / (sine * sine))


def pinhole_parameters(
    name: str,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
    width: int,
    height: int,
    *,
    extrinsics: Extrinsics | None = None,
) -> PinholeParameters:
    """Build canonical simplecv pinhole parameters from on-wire calibration."""
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RUB",
        fl_x=fx,
        fl_y=fy,
        cx=cx,
        cy=cy,
        width=width,
        height=height,
    )
    return PinholeParameters(
        name=name,
        extrinsics=identity_extrinsics() if extrinsics is None else extrinsics,
        intrinsics=intrinsics,
    )


def calibration_key(pinhole: Pinhole) -> CalibrationKey:
    """Return the rounded intrinsics and exact resolution dedupe key."""
    intrinsics: Intrinsics = pinhole.intrinsics
    assert intrinsics.fl_x is not None
    assert intrinsics.fl_y is not None
    assert intrinsics.cx is not None
    assert intrinsics.cy is not None
    rounded_intrinsics: tuple[int, int, int, int] = (
        round(intrinsics.fl_x),
        round(intrinsics.fl_y),
        round(intrinsics.cx),
        round(intrinsics.cy),
    )
    return (rounded_intrinsics, (intrinsics.width, intrinsics.height))


def pinhole_archetype(pinhole: PinholeParameters) -> PinholeWithDistortion:
    """Build a Rerun archetype from canonical simplecv camera parameters."""
    return PinholeWithDistortion.from_camera(
        pinhole,
        image_plane_distance=0.3,
        include_distortion=False,
    )


def scaled_pinhole(pinhole: PinholeParameters, dst_w: int, dst_h: int) -> PinholeParameters:
    """Scale camera intrinsics from one image resolution to another."""
    intrinsics: Intrinsics = rescale_intri(pinhole.intrinsics, target_width=dst_w, target_height=dst_h)
    return PinholeParameters(
        name=pinhole.name,
        extrinsics=pinhole.extrinsics,
        intrinsics=intrinsics,
        distortion=pinhole.distortion,
    )
