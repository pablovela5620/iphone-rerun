"""Pure camera geometry and typed logging keys."""

from dataclasses import dataclass
import math
from typing import Final, TypeAlias

import numpy as np
import rerun as rr
from simplecv.camera_parameters import Extrinsics, Intrinsics, PinholeParameters, rescale_intri
from simplecv.rig import identity_extrinsics

from iphone_rerun.streams import CameraMode

CalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int]]
LowresCalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int], tuple[int, int]]
Pinhole: TypeAlias = PinholeParameters
WorldKey: TypeAlias = tuple[str, int]

C_DEVICE_FROM_RIG_XYZW: Final[tuple[float, float, float, float]] = (0.0, 0.0, -(2**-0.5), 2**-0.5)
"""Sensor-native rig axes expressed in the CoreMotion device frame."""
B_YUP_FROM_ZUP_XYZW: Final[tuple[float, float, float, float]] = (-(2**-0.5), 0.0, 0.0, 2**-0.5)
"""CoreMotion Z-up reference frame expressed in Rerun's Y-up world."""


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


def quaternion_multiply(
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


def motion_rig_quaternion(attitude_xyzw: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Map CoreMotion reference-from-device attitude into Y-up world-from-rig."""
    if not all(math.isfinite(value) for value in attitude_xyzw):
        raise ValueError("motion attitude quaternion must be finite")
    composed_xyzw: tuple[float, float, float, float] = quaternion_multiply(
        quaternion_multiply(B_YUP_FROM_ZUP_XYZW, attitude_xyzw), C_DEVICE_FROM_RIG_XYZW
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


def pinhole_archetype(pinhole: PinholeParameters) -> rr.Pinhole:
    """Build a Rerun archetype from canonical simplecv camera parameters."""
    intrinsics: Intrinsics = pinhole.intrinsics
    return rr.Pinhole(
        image_from_camera=intrinsics.k_matrix,
        resolution=[intrinsics.width, intrinsics.height],
        camera_xyz=rr.ViewCoordinates.RUB,
        image_plane_distance=0.3,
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
