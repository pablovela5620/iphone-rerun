"""Explicit-recording Rerun visualization helpers for alignment QA."""

from typing import Any, Final, TypeAlias

import cv2
import numpy as np
import rerun as rr
from numpy import ndarray
from simplecv.camera_parameters import Intrinsics

from iphone_rerun.apriltag.detect import CameraDetections
from iphone_rerun.board import AprilTagBoardSpec

Mat4: TypeAlias = ndarray
BOARD_PATH: Final[str] = "world/board"
DETECTION_GREEN: Final[tuple[int, int, int]] = (40, 200, 80)
PROJECTED_GREEN: Final[tuple[int, int, int, int]] = (40, 200, 80, 120)
AXIS_LENGTH_M: Final[float] = 0.09
OUTLINE_LIFT_M: Final[float] = 0.0005
AXIS_COLORS: Final[tuple[tuple[int, int, int], ...]] = (
    (255, 0, 0),
    (0, 255, 0),
    (0, 0, 255),
)


def log_board_static(recording: Any, board: AprilTagBoardSpec) -> None:
    """Log the physical board outline and axes in the shared world."""
    lift_m: ndarray = np.asarray([0.0, 0.0, OUTLINE_LIFT_M], dtype=np.float64)
    outlines_m: list[ndarray] = [
        outline + lift_m
        for outline in [
            board.board_outline(),
            *[board.tag_outline(tag_id) for tag_id in sorted(board.tag_ids)],
        ]
    ]
    recording.log(
        f"{BOARD_PATH}/outline",
        rr.LineStrips3D(outlines_m, colors=[DETECTION_GREEN] * len(outlines_m)),
        static=True,
    )
    recording.log(
        f"{BOARD_PATH}/axes",
        rr.Arrows3D(
            origins=np.zeros((3, 3), dtype=np.float64),
            vectors=np.asarray(
                [
                    [AXIS_LENGTH_M, 0.0, 0.0],
                    [0.0, AXIS_LENGTH_M, 0.0],
                    [0.0, 0.0, AXIS_LENGTH_M],
                ],
                dtype=np.float64,
            ),
            colors=list(AXIS_COLORS),
        ),
        static=True,
    )


def log_detections_2d(recording: Any, pinhole_path: str, detections: CameraDetections) -> None:
    """Log decoded tag quads and corners below the source pinhole."""
    strips_px: list[ndarray] = [
        np.vstack([corners_px, corners_px[:1]]) for corners_px in detections.corners_px
    ]
    points_px: ndarray = (
        detections.corners_px.reshape(-1, 2)
        if detections.corners_px.size
        else np.empty((0, 2), dtype=np.float64)
    )
    recording.log(
        f"{pinhole_path}/tags",
        rr.LineStrips2D(strips_px, colors=[DETECTION_GREEN] * len(strips_px)),
    )
    recording.log(
        f"{pinhole_path}/tag_corners",
        rr.Points2D(points_px, radii=2.0, colors=DETECTION_GREEN),
    )


def log_projected_board_2d(
    recording: Any,
    pinhole_path: str,
    board: AprilTagBoardSpec,
    cam_T_board: Mat4,
    intrinsics: Intrinsics,
) -> None:
    """Project solved board outlines and axes into one camera QA view."""
    projected_strips_px: list[ndarray] = []
    outlines_m: list[ndarray] = [
        board.board_outline(),
        *[board.tag_outline(tag_id) for tag_id in sorted(board.tag_ids)],
    ]
    for outline_m in outlines_m:
        projected_px: ndarray | None = _project_outline(outline_m, cam_T_board, intrinsics)
        if projected_px is not None:
            projected_strips_px.append(projected_px)
    recording.log(
        f"{pinhole_path}/board_projection",
        rr.LineStrips2D(
            projected_strips_px,
            colors=[PROJECTED_GREEN] * len(projected_strips_px),
        ),
    )
    axis_segments_m: tuple[ndarray, ...] = (
        np.asarray([[0.0, 0.0, 0.0], [AXIS_LENGTH_M, 0.0, 0.0]], dtype=np.float64),
        np.asarray([[0.0, 0.0, 0.0], [0.0, AXIS_LENGTH_M, 0.0]], dtype=np.float64),
        np.asarray([[0.0, 0.0, 0.0], [0.0, 0.0, AXIS_LENGTH_M]], dtype=np.float64),
    )
    axis_strips_px: list[ndarray] = []
    axis_colors: list[tuple[int, int, int]] = []
    for segment_m, color in zip(axis_segments_m, AXIS_COLORS, strict=True):
        segment_px: ndarray | None = _project_outline(segment_m, cam_T_board, intrinsics)
        if segment_px is not None:
            axis_strips_px.append(segment_px)
            axis_colors.append(color)
    recording.log(
        f"{pinhole_path}/board_axes",
        rr.LineStrips2D(axis_strips_px, colors=axis_colors, radii=3.0),
    )


def _project_outline(outline_m: ndarray, cam_T_board: Mat4, intrinsics: Intrinsics) -> ndarray | None:
    """Project an outline, rejecting geometry behind the camera."""
    transform: ndarray = np.asarray(cam_T_board, dtype=np.float64)
    camera_points_m: ndarray = (transform[:3, :3] @ outline_m.T).T + transform[:3, 3]
    if bool(np.any(camera_points_m[:, 2] <= 0.0)):
        return None
    rvec: ndarray = cv2.Rodrigues(transform[:3, :3])[0]
    projected_px: ndarray = cv2.projectPoints(
        outline_m,
        rvec,
        transform[:3, 3],
        np.asarray(intrinsics.k_matrix, dtype=np.float64),
        None,
    )[0].reshape(-1, 2)
    lower_px: ndarray = np.asarray([-intrinsics.width, -intrinsics.height], dtype=np.float64)
    upper_px: ndarray = np.asarray([2 * intrinsics.width, 2 * intrinsics.height], dtype=np.float64)
    return np.clip(projected_px, lower_px, upper_px)
