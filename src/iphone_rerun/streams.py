"""Logical stream identifiers shared by coordinator-side Python code."""

from typing import Final

CALIBRATION_PREFIX: Final[str] = "calibration/"
VIDEO_ULTRAWIDE: Final[str] = "video/ultrawide"
VIDEO_WIDE: Final[str] = "video/wide"
POSE_ARKIT: Final[str] = "pose/arkit"
IMU_MOTION: Final[str] = "imu/motion"
DEPTH_ARKIT: Final[str] = "depth/arkit"
CONFIDENCE_ARKIT: Final[str] = "confidence/arkit"
