"""Logical stream identifiers shared by coordinator-side Python code."""

from typing import Final

VIDEO_ULTRAWIDE: Final[str] = "video/ultrawide"
VIDEO_WIDE: Final[str] = "video/wide"
# Cross-language capture-mode contract with Swift CaptureMode.cameraName.
ARKIT_CAMERA: Final[str] = "arkit-rgb"
DUAL_CAMERA: Final[str] = "rear-dual"
ULTRAWIDE_CAMERA: Final[str] = "rear-ultra-wide"
POSE_ARKIT: Final[str] = "pose/arkit"
IMU_MOTION: Final[str] = "imu/motion"
DEPTH_ARKIT: Final[str] = "depth/arkit"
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
    return f"{dual_camera_entity(node_id, camera)}/video"
