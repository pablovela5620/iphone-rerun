"""Pure camera geometry and typed logging keys."""

from collections.abc import MutableMapping
from dataclasses import dataclass
import math
from typing import Any, Final, TypeAlias, TypeVar

import rerun as rr

from iphone_rerun.streams import CameraMode

CalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int]]
LowresCalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int], tuple[int, int]]
Pinhole: TypeAlias = tuple[float, float, float, float, int, int]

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
    stream_id: str
    """Protocol stream identifier."""


@dataclass(frozen=True, slots=True)
class NodeMode:
    """Latest capture run and camera mode observed for one node."""

    session_id: str
    """Capture session containing the mode."""
    stream_epoch: int
    """Epoch within the capture session."""
    camera: CameraMode
    """Active camera mode."""

    def matches_run(self, session_id: str, stream_epoch: int) -> bool:
        """Return whether the supplied session and epoch identify this run."""
        return self.session_id == session_id and self.stream_epoch == stream_epoch


@dataclass(frozen=True, slots=True)
class BlueprintLayout:
    """Viewer layout already sent for one node."""

    camera: CameraMode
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


def calibration_key(pinhole: Pinhole) -> CalibrationKey:
    """Return the rounded intrinsics and exact resolution dedupe key."""
    rounded_intrinsics: tuple[int, int, int, int] = (
        round(pinhole[0]),
        round(pinhole[1]),
        round(pinhole[2]),
        round(pinhole[3]),
    )
    return (rounded_intrinsics, (pinhole[4], pinhole[5]))


def pinhole_archetype(fx: float, fy: float, cx: float, cy: float, width: int, height: int) -> rr.Pinhole:
    """Build the shared camera pinhole archetype."""
    return rr.Pinhole(
        image_from_camera=[[fx, 0.0, cx], [0.0, fy, cy], [0.0, 0.0, 1.0]],
        resolution=[width, height],
        camera_xyz=rr.ViewCoordinates.RUB,
        image_plane_distance=0.3,
    )


def scaled_pinhole(
    fx: float, fy: float, cx: float, cy: float, src_w: int, src_h: int, dst_w: int, dst_h: int
) -> Pinhole:
    """Scale camera intrinsics from one image resolution to another."""
    scale_x: float = dst_w / src_w
    scale_y: float = dst_h / src_h
    return (fx * scale_x, fy * scale_y, cx * scale_x, cy * scale_y, dst_w, dst_h)


KeyT = TypeVar("KeyT")
DedupeT = TypeVar("DedupeT")


def ensure_lowres_pinhole(
    recording: Any,
    entity_path: str,
    dedupe_store: MutableMapping[KeyT, DedupeT],
    store_key: KeyT,
    dedupe_value: DedupeT,
    source_pinhole: Pinhole,
    destination_wh: tuple[int, int],
) -> Pinhole:
    """Scale and conditionally log one low-resolution pinhole."""
    lowres_pinhole: Pinhole = scaled_pinhole(*source_pinhole, *destination_wh)
    if dedupe_store.get(store_key) != dedupe_value:
        recording.log(entity_path, pinhole_archetype(*lowres_pinhole))
        dedupe_store[store_key] = dedupe_value
    return lowres_pinhole
