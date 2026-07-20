"""Synthetic AprilTag board rendering shared by tests and demos."""

from typing import Any

import cv2
import numpy as np
from jaxtyping import Float, UInt8
from numpy import ndarray
from simplecv.camera_parameters import Intrinsics

from iphone_rerun.board import AprilTagBoardSpec


def render_board(
    board: AprilTagBoardSpec,
    cam_T_board: Float[ndarray, "4 4"],
    intrinsics: Intrinsics,
) -> UInt8[ndarray, "height width"]:
    """Render a planar AprilTag board through an ideal pinhole camera.

    Args:
        board: Physical board specification whose coordinates use metres.
        cam_T_board: Float64 OpenCV-RDF camera-from-board transform with shape ``(4, 4)``.
        intrinsics: OpenCV-RDF pinhole intrinsics for the output resolution.

    Returns:
        Grayscale uint8 image with shape ``(intrinsics.height, intrinsics.width)``.
    """
    transform_4x4: Float[ndarray, "4 4"] = np.asarray(cam_T_board, dtype=np.float64)
    if transform_4x4.shape != (4, 4) or not np.isfinite(transform_4x4).all():
        raise ValueError("cam_T_board must be a finite 4x4 transform")
    if intrinsics.camera_conventions != "RDF":
        raise ValueError("synthetic board rendering requires RDF intrinsics")

    canvas_hw: UInt8[ndarray, "height width"] = np.full(
        (intrinsics.height, intrinsics.width),
        255,
        dtype=np.uint8,
    )
    rotation_vector: Float[ndarray, "3 1"] = cv2.Rodrigues(transform_4x4[:3, :3])[0]
    dictionary: Any = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_36h11)
    marker_side_px: int = 256
    source_corners_px: Float[ndarray, "4 2"] = np.asarray(
        [
            [marker_side_px - 1.0, 0.0],
            [marker_side_px - 1.0, marker_side_px - 1.0],
            [0.0, marker_side_px - 1.0],
            [0.0, 0.0],
        ],
        dtype=np.float32,
    )
    for tag_id in sorted(board.tag_ids):
        marker_hw: UInt8[ndarray, "marker_height marker_width"] = cv2.aruco.generateImageMarker(
            dictionary,
            tag_id,
            marker_side_px,
        )
        corners_px: Float[ndarray, "4 2"] = cv2.projectPoints(
            board.tag_corners_board(tag_id),
            rotation_vector,
            transform_4x4[:3, 3],
            intrinsics.k_matrix,
            None,
        )[0].reshape(4, 2)
        homography_3x3: Float[ndarray, "3 3"] = cv2.getPerspectiveTransform(
            source_corners_px,
            corners_px.astype(np.float32),
        )
        warped_hw: UInt8[ndarray, "height width"] = cv2.warpPerspective(
            marker_hw,
            homography_3x3,
            (intrinsics.width, intrinsics.height),
            flags=cv2.INTER_NEAREST,
            borderValue=255,
        )
        canvas_hw = np.minimum(canvas_hw, warped_hw)
    return canvas_hw
