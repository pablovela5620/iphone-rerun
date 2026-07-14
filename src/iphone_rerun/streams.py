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
