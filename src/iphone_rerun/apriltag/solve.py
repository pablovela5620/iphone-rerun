"""AprilTag board pose solving, pose fusion, and convergence."""

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Literal, TypeAlias, cast

import cv2
import numpy as np
from jaxtyping import Float
from numpy import ndarray
from simplecv.camera_parameters import Intrinsics

from iphone_rerun.apriltag.detect import CameraDetections
from iphone_rerun.board import AprilTagBoardSpec, TagRotationDeg

Mat4: TypeAlias = Float[ndarray, "4 4"]
ConvergenceState: TypeAlias = Literal["searching", "converging", "frozen"]

POSE_AMBIGUITY_RATIO: float = 2.0
"""Runner-up IPPE solution RMSE must exceed the winner's by this factor."""


@dataclass(frozen=True, slots=True)
class BoardPoseSolve:
    """Accepted board pose in one camera frame."""

    cam_T_board: Mat4
    """Transform mapping board-frame points into the camera frame."""
    reproj_rmse_px: float
    """Root-mean-square corner reprojection residual in pixels."""
    n_tags: int
    """Number of decoded tags contributing to this solve."""

    @property
    def weight(self) -> float:
        """Return the required corner-count and residual fusion weight."""
        return 4.0 * float(self.n_tags) / (1.0 + self.reproj_rmse_px)


@dataclass(frozen=True, slots=True)
class PoseSpread:
    """Maximum pairwise spread over the bounded convergence window."""

    translation_m: float
    """Maximum pairwise translation distance in metres."""
    rotation_deg: float
    """Maximum pairwise geodesic rotation distance in degrees."""


@dataclass(frozen=True, slots=True)
class ResidualStats:
    """Reprojection residual summary over the bounded convergence window."""

    count: int
    """Number of retained accepted solves."""
    mean_px: float
    """Mean reprojection RMSE in pixels."""
    min_px: float
    """Minimum reprojection RMSE in pixels."""
    max_px: float
    """Maximum reprojection RMSE in pixels."""


@dataclass(frozen=True, slots=True)
class PoseConvergenceSnapshot:
    """Detached state and diagnostics for one node's bounded pose fusion."""

    state: ConvergenceState
    """Search, convergence, or immutable frozen state."""
    accepted_count: int
    """Accepted candidates accumulated before freeze."""
    rejected_counts: dict[str, int]
    """Rejected candidates by stable reason before freeze."""
    pose: Mat4 | None
    """Current fused pose, or ``None`` before the first accepted candidate."""
    spread: PoseSpread
    """Pose spread over the retained window."""
    residuals: ResidualStats
    """Reprojection statistics over the retained window."""


@dataclass(slots=True)
class PoseConvergence:
    """Bounded weighted fusion that becomes immutable after stable convergence."""

    min_solves: int = 10
    """Accepted candidate count required before freezing."""
    window_size: int = 14
    """Maximum and required convergence-window length."""
    max_translation_spread_m: float = 0.02
    """Largest allowed pairwise translation spread at freeze."""
    max_rotation_spread_deg: float = 1.5
    """Largest allowed pairwise rotation spread at freeze."""
    _poses: deque[Mat4] = field(init=False)
    """Bounded candidate poses."""
    _weights: deque[float] = field(init=False)
    """Fusion weights aligned with ``_poses``."""
    _rmses_px: deque[float] = field(init=False)
    """Reprojection residuals aligned with ``_poses``."""
    _accepted_count: int = 0
    """Accepted candidates observed before freeze."""
    _rejected_counts: dict[str, int] = field(default_factory=dict)
    """Rejected candidates observed before freeze."""
    _frozen_pose: Mat4 | None = None
    """Immutable pose after convergence."""

    def __post_init__(self) -> None:
        """Validate thresholds and allocate bounded windows."""
        if self.min_solves <= 0 or self.window_size < self.min_solves:
            raise ValueError("window_size must be at least the positive min_solves")
        if self.max_translation_spread_m < 0.0 or self.max_rotation_spread_deg < 0.0:
            raise ValueError("spread thresholds must be non-negative")
        self._poses = deque(maxlen=self.window_size)
        self._weights = deque(maxlen=self.window_size)
        self._rmses_px = deque(maxlen=self.window_size)

    @property
    def frozen(self) -> bool:
        """Return whether this fusion has stopped accumulating."""
        return self._frozen_pose is not None

    def add(
        self,
        pose: Mat4,
        *,
        n_tags: int,
        reproj_rmse_px: float,
    ) -> PoseConvergenceSnapshot:
        """Add one accepted candidate unless the fusion is already frozen."""
        if self.frozen:
            return self.snapshot()
        candidate: Mat4 = np.asarray(pose, dtype=np.float64)
        if candidate.shape != (4, 4) or not np.isfinite(candidate).all():
            raise ValueError("pose must be a finite 4x4 transform")
        if n_tags <= 0 or reproj_rmse_px < 0.0 or not np.isfinite(reproj_rmse_px):
            raise ValueError("accepted solve metrics must be finite and positive")
        weight: float = 4.0 * float(n_tags) / (1.0 + reproj_rmse_px)
        self._poses.append(candidate.copy())
        self._weights.append(weight)
        self._rmses_px.append(reproj_rmse_px)
        self._accepted_count += 1
        if self._accepted_count >= self.min_solves and len(self._poses) == self.window_size:
            # Freeze on the consensus cluster rather than the whole window:
            # residual mirror flips and badly-conditioned near-frontal solves
            # land far from the median and would hold max-pairwise spread above
            # any usable gate forever.
            consensus: list[int] = self._consensus_indices()
            if len(consensus) >= self.min_solves:
                poses: list[Mat4] = list(self._poses)
                weights: list[float] = list(self._weights)
                self._frozen_pose = fuse_poses(
                    [poses[index] for index in consensus],
                    [weights[index] for index in consensus],
                )
        return self.snapshot()

    def _consensus_indices(self) -> list[int]:
        """Return window indices within the spread gates of the median pose."""
        poses: list[Mat4] = list(self._poses)
        translations: Float[ndarray, "n 3"] = np.stack([pose[:3, 3] for pose in poses])
        median_translation: Float[ndarray, "3"] = np.median(translations, axis=0)
        anchor_index: int = int(
            np.argmin(np.linalg.norm(translations - median_translation, axis=1))
        )
        anchor_rotation: Float[ndarray, "3 3"] = poses[anchor_index][:3, :3]
        return [
            index
            for index, pose in enumerate(poses)
            if float(np.linalg.norm(pose[:3, 3] - median_translation)) <= self.max_translation_spread_m
            and rotation_error_deg(pose[:3, :3], anchor_rotation) <= self.max_rotation_spread_deg
        ]

    def reject(self, reason: str) -> PoseConvergenceSnapshot:
        """Count one rejected candidate before freeze."""
        if not self.frozen:
            self._rejected_counts[reason] = self._rejected_counts.get(reason, 0) + 1
        return self.snapshot()

    def snapshot(self) -> PoseConvergenceSnapshot:
        """Return detached current pose, spread, residual, and counter state."""
        pose: Mat4 | None
        if self._frozen_pose is not None:
            pose = self._frozen_pose.copy()
            state: ConvergenceState = "frozen"
        elif self._poses:
            pose = fuse_poses(list(self._poses), list(self._weights))
            state = "converging"
        else:
            pose = None
            state = "searching"
        return PoseConvergenceSnapshot(
            state=state,
            accepted_count=self._accepted_count,
            rejected_counts=dict(self._rejected_counts),
            pose=pose,
            spread=self._spread(),
            residuals=self._residual_stats(),
        )

    def _spread(self) -> PoseSpread:
        """Compute maximum pairwise pose spread in the retained window."""
        translation_spread_m: float = 0.0
        rotation_spread_deg: float = 0.0
        poses: list[Mat4] = list(self._poses)
        for first_index, first in enumerate(poses):
            for second in poses[first_index + 1 :]:
                translation_spread_m = max(
                    translation_spread_m,
                    float(np.linalg.norm(first[:3, 3] - second[:3, 3])),
                )
                rotation_spread_deg = max(
                    rotation_spread_deg,
                    rotation_error_deg(first[:3, :3], second[:3, :3]),
                )
        return PoseSpread(translation_m=translation_spread_m, rotation_deg=rotation_spread_deg)

    def _residual_stats(self) -> ResidualStats:
        """Summarize retained reprojection residuals."""
        if not self._rmses_px:
            return ResidualStats(count=0, mean_px=0.0, min_px=0.0, max_px=0.0)
        values_px: ndarray = np.asarray(self._rmses_px, dtype=np.float64)
        return ResidualStats(
            count=len(self._rmses_px),
            mean_px=float(np.mean(values_px)),
            min_px=float(np.min(values_px)),
            max_px=float(np.max(values_px)),
        )


def _camera_matrix(intrinsics: Intrinsics) -> Float[ndarray, "3 3"]:
    """Return validated float64 intrinsics for OpenCV."""
    if intrinsics.camera_conventions != "RDF":
        raise ValueError("AprilTag solve intrinsics must use OpenCV RDF camera coordinates")
    camera_matrix_3x3: Float[ndarray, "3 3"] = np.asarray(intrinsics.k_matrix, dtype=np.float64)
    if camera_matrix_3x3.shape != (3, 3) or not np.isfinite(camera_matrix_3x3).all():
        raise ValueError("intrinsics must contain a finite 3x3 camera matrix")
    return camera_matrix_3x3


def solve_board_pose(
    detections: CameraDetections,
    board: AprilTagBoardSpec,
    intrinsics: Intrinsics,
    *,
    max_reproj_rmse_px: float = 3.0,
    prior_cam_T_board: Mat4 | None = None,
    depth_probe: Callable[[Mat4], float | None] | None = None,
) -> BoardPoseSolve | None:
    """Solve ``cam_T_board`` with planar IPPE and a zero-distortion residual gate.

    ``depth_probe`` resolves the planar mirror ambiguity from registered depth.
    When depth is unusable, ``prior_cam_T_board`` resolves it by proximity;
    without either signal, ambiguous frames are rejected.
    """
    if not detections.tag_ids:
        return None
    if detections.corners_px.shape != (len(detections.tag_ids), 4, 2):
        raise ValueError("detections.corners_px must have shape (len(tag_ids), 4, 2)")
    object_points_m: Float[ndarray, "n_corners 3"] = np.vstack(
        [board.tag_corners_board(tag_id) for tag_id in detections.tag_ids]
    )
    image_points_px: Float[ndarray, "n_corners 2"] = detections.corners_px.reshape(-1, 2).astype(np.float64)
    camera_matrix_3x3: Float[ndarray, "3 3"] = _camera_matrix(intrinsics)
    n_solutions, rotation_vectors, translation_vectors, _errors = cv2.solvePnPGeneric(
        object_points_m,
        image_points_px,
        camera_matrix_3x3,
        None,
        flags=cv2.SOLVEPNP_IPPE,
    )
    if int(n_solutions) < 1:
        return None
    rmse_by_solution: list[float] = []
    for rotation_vector, translation_vector in zip(rotation_vectors, translation_vectors, strict=True):
        projected_px: Float[ndarray, "n_corners 2"] = cv2.projectPoints(
            object_points_m,
            np.asarray(rotation_vector, dtype=np.float64),
            np.asarray(translation_vector, dtype=np.float64),
            camera_matrix_3x3,
            None,
        )[0].reshape(-1, 2)
        residuals_px: Float[ndarray, "n_corners 2"] = projected_px - image_points_px
        rmse_by_solution.append(float(np.sqrt(np.mean(np.sum(np.square(residuals_px), axis=1)))))
    best_index: int = int(np.argmin(rmse_by_solution))
    reproj_rmse_px: float = rmse_by_solution[best_index]
    if not np.isfinite(reproj_rmse_px) or reproj_rmse_px > max_reproj_rmse_px:
        return None
    if len(rmse_by_solution) > 1:
        runner_up_rmse_px: float = float(sorted(rmse_by_solution)[1])
        # Planar IPPE has a two-fold mirror ambiguity near frontal viewing where
        # BOTH poses reproject almost perfectly; a flip between them moves the
        # camera by metres while staying under any residual gate. Accept only a
        # decisive residual gap, registered-depth agreement, or (when depth is
        # unusable) proximity to a prior pose.
        if runner_up_rmse_px < POSE_AMBIGUITY_RATIO * reproj_rmse_px:
            candidate_indices: list[int] = [
                index
                for index, rmse_px in enumerate(rmse_by_solution)
                if np.isfinite(rmse_px) and rmse_px <= max_reproj_rmse_px
            ]
            depth_residuals_m: list[tuple[float, int]] = []
            if depth_probe is not None:
                for candidate_index in candidate_indices:
                    candidate_cam_T_board: Mat4 = np.eye(4, dtype=np.float64)
                    candidate_cam_T_board[:3, :3] = cv2.Rodrigues(
                        np.asarray(rotation_vectors[candidate_index], dtype=np.float64)
                    )[0]
                    candidate_cam_T_board[:3, 3] = np.asarray(
                        translation_vectors[candidate_index], dtype=np.float64
                    ).reshape(3)
                    depth_residual_m: float | None = depth_probe(candidate_cam_T_board)
                    if depth_residual_m is not None and np.isfinite(depth_residual_m):
                        depth_residuals_m.append((depth_residual_m, candidate_index))
            if depth_residuals_m:
                winning_depth_residual_m: float
                winning_depth_residual_m, best_index = min(depth_residuals_m)
                if winning_depth_residual_m > 0.10:
                    return None
            else:
                if prior_cam_T_board is None:
                    return None
                prior_rotation_3x3: Float[ndarray, "3 3"] = np.asarray(
                    prior_cam_T_board[:3, :3], dtype=np.float64
                )
                best_index = min(
                    candidate_indices,
                    key=lambda index: rotation_error_deg(
                        cv2.Rodrigues(np.asarray(rotation_vectors[index], dtype=np.float64))[0],
                        prior_rotation_3x3,
                    ),
                )
            reproj_rmse_px = rmse_by_solution[best_index]
    rotation_3x3: Float[ndarray, "3 3"] = cv2.Rodrigues(
        np.asarray(rotation_vectors[best_index], dtype=np.float64)
    )[0]
    cam_T_board: Mat4 = np.eye(4, dtype=np.float64)
    cam_T_board[:3, :3] = rotation_3x3
    cam_T_board[:3, 3] = np.asarray(translation_vectors[best_index], dtype=np.float64).reshape(3)
    return BoardPoseSolve(cam_T_board=cam_T_board, reproj_rmse_px=reproj_rmse_px, n_tags=len(detections.tag_ids))


def resolve_tag_rotation(
    detections: CameraDetections,
    board: AprilTagBoardSpec,
    intrinsics: Intrinsics,
    *,
    max_reproj_rmse_px: float = 3.0,
) -> TagRotationDeg | None:
    """Resolve physical print rotation with an unambiguous four-hypothesis sweep."""
    if len(detections.tag_ids) < 2:
        return None
    scored: list[tuple[float, TagRotationDeg]] = []
    for rotation in (0, 90, 180, 270):
        rotation_deg: TagRotationDeg = cast(TagRotationDeg, rotation)
        candidate: BoardPoseSolve | None = solve_board_pose(
            detections,
            replace(board, tag_rotation_deg=rotation_deg),
            intrinsics,
            max_reproj_rmse_px=float("inf"),
        )
        scored.append((float("inf") if candidate is None else candidate.reproj_rmse_px, rotation_deg))
    scored.sort()
    best_rmse_px: float = scored[0][0]
    best_rotation: TagRotationDeg = scored[0][1]
    runner_up_rmse_px: float = scored[1][0]
    if best_rmse_px <= max_reproj_rmse_px and runner_up_rmse_px >= 2.0 * max_reproj_rmse_px:
        return best_rotation
    return None


def rotation_error_deg(actual_3x3: ndarray, expected_3x3: ndarray) -> float:
    """Return the geodesic angle between two rotation matrices in degrees."""
    delta_3x3: ndarray = np.asarray(expected_3x3, dtype=np.float64).T @ np.asarray(actual_3x3, dtype=np.float64)
    cosine: float = float(np.clip((np.trace(delta_3x3) - 1.0) / 2.0, -1.0, 1.0))
    return float(np.rad2deg(np.arccos(cosine)))


def world_T_rig_from_camera(cam_T_board: Mat4, cam_T_rig: Mat4) -> Mat4:
    """Map a camera board solve through static camera-from-rig calibration."""
    return np.linalg.inv(cam_T_board) @ cam_T_rig


def world_T_vioworld_from_arkit(cam_T_board: Mat4, vioworld_T_cam: Mat4) -> Mat4:
    """Recover the board-world anchor for one ARKit VIO world."""
    return np.linalg.inv(cam_T_board) @ np.linalg.inv(vioworld_T_cam)


def fuse_poses(poses: list[Mat4], weights: list[float]) -> Mat4:
    """Fuse translations linearly and rotations with a weighted chordal SVD mean."""
    if not poses:
        raise ValueError("at least one pose is required")
    if len(poses) != len(weights):
        raise ValueError("poses and weights must have the same length")
    weights_array: ndarray = np.asarray(weights, dtype=np.float64)
    total_weight: float = float(np.sum(weights_array))
    if not np.isfinite(weights_array).all() or total_weight <= 0.0:
        raise ValueError("weights must be finite and sum to a positive value")
    translation_sum_xyz: ndarray = np.zeros(3, dtype=np.float64)
    rotation_sum_3x3: ndarray = np.zeros((3, 3), dtype=np.float64)
    for pose, weight in zip(poses, weights, strict=True):
        translation_sum_xyz += weight * pose[:3, 3]
        rotation_sum_3x3 += weight * pose[:3, :3]
    u_3x3: ndarray
    singular_values: ndarray
    vh_3x3: ndarray
    u_3x3, singular_values, vh_3x3 = np.linalg.svd(rotation_sum_3x3)
    del singular_values
    rotation_3x3: ndarray = u_3x3 @ vh_3x3
    if np.linalg.det(rotation_3x3) < 0.0:
        u_3x3[:, -1] *= -1.0
        rotation_3x3 = u_3x3 @ vh_3x3
    fused_pose: Mat4 = np.eye(4, dtype=np.float64)
    fused_pose[:3, :3] = rotation_3x3
    fused_pose[:3, 3] = translation_sum_xyz / total_weight
    return fused_pose
