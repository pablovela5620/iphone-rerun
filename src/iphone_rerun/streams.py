"""Logical stream identifiers shared by coordinator-side Python code."""

from enum import StrEnum
from typing import Final

VIDEO_ULTRAWIDE: Final[str] = "video/ultrawide"
VIDEO_WIDE: Final[str] = "video/wide"


class CameraMode(StrEnum):
    """Capture modes shared across the coordinator and iPhone wire protocol."""

    ARKIT = "arkit-rgb"
    DUAL = "rear-dual"
    ULTRAWIDE = "rear-ultra-wide"


# Cross-language capture-mode contract with Swift CaptureMode.cameraName.
ARKIT_CAMERA: Final[str] = CameraMode.ARKIT
DUAL_CAMERA: Final[str] = CameraMode.DUAL
ULTRAWIDE_CAMERA: Final[str] = CameraMode.ULTRAWIDE
POSE_ARKIT: Final[str] = "pose/arkit"
POSE_MOTION: Final[str] = "pose/motion"
IMU_MOTION: Final[str] = "imu/motion"
DEPTH_ARKIT: Final[str] = "depth/arkit"
DEPTH_LIDAR: Final[str] = "depth/lidar"
CONFIDENCE_ARKIT: Final[str] = "confidence/arkit"


def arkit_pinhole_entity(node_id: str) -> str:
    """Return the posed ARKit camera pinhole entity path."""
    return f"{node_id}/world/camera/pinhole"


def arkit_pinhole_lowres_entity(node_id: str) -> str:
    """Return the depth-resolution ARKit pinhole entity path."""
    return f"{node_id}/world/camera/pinhole_lowres"


def dual_rig_entity(node_id: str) -> str:
    """Return the dual-camera rig entity path."""
    return f"video/{node_id}"


def dual_camera_entity(node_id: str, camera: str) -> str:
    """Return one camera entity below a dual-camera rig."""
    return f"{dual_rig_entity(node_id)}/{camera}"


def dual_video_entity(node_id: str, camera: str) -> str:
    """Return one encoded-video entity below a dual camera."""
    return f"{dual_pinhole_entity(node_id, camera)}/video"


def dual_pinhole_entity(node_id: str, camera: str) -> str:
    """Return one calibrated pinhole below a dual camera transform."""
    return f"{dual_camera_entity(node_id, camera)}/pinhole"


def dual_pinhole_lowres_entity(node_id: str) -> str:
    """Return the LiDAR-resolution pinhole below the dual wide camera."""
    return f"{dual_camera_entity(node_id, 'wide')}/pinhole_lowres"


def dual_depth_entity(node_id: str) -> str:
    """Return dual-mode LiDAR depth below its scaled wide pinhole."""
    return f"{dual_pinhole_lowres_entity(node_id)}/depth"
