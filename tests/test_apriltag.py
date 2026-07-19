"""Closed-loop AprilTag detection, solving, and convergence tests."""

from dataclasses import replace
from types import SimpleNamespace

import cv2
import numpy as np
from simplecv.camera_parameters import Intrinsics

from iphone_rerun.apriltag.detect import CameraDetections, DecoderRegistry, detect_tags, make_decoder
from iphone_rerun.apriltag.solve import (
    BoardPoseSolve,
    PoseConvergence,
    PoseConvergenceSnapshot,
    fuse_poses,
    rotation_error_deg,
    resolve_tag_rotation,
    solve_board_pose,
    world_T_vioworld_from_arkit,
)
from iphone_rerun.board import AprilTagBoardSpec


def _transform(rotation_3x3: np.ndarray, translation_xyz: tuple[float, float, float]) -> np.ndarray:
    transform_4x4: np.ndarray = np.eye(4, dtype=np.float64)
    transform_4x4[:3, :3] = rotation_3x3
    transform_4x4[:3, 3] = np.asarray(translation_xyz, dtype=np.float64)
    return transform_4x4


def _rotx(angle_rad: float) -> np.ndarray:
    cosine: float = float(np.cos(angle_rad))
    sine: float = float(np.sin(angle_rad))
    return np.asarray([[1.0, 0.0, 0.0], [0.0, cosine, -sine], [0.0, sine, cosine]], dtype=np.float64)


def _roty(angle_rad: float) -> np.ndarray:
    cosine: float = float(np.cos(angle_rad))
    sine: float = float(np.sin(angle_rad))
    return np.asarray([[cosine, 0.0, sine], [0.0, 1.0, 0.0], [-sine, 0.0, cosine]], dtype=np.float64)


def _rotz(angle_rad: float) -> np.ndarray:
    cosine: float = float(np.cos(angle_rad))
    sine: float = float(np.sin(angle_rad))
    return np.asarray([[cosine, -sine, 0.0], [sine, cosine, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)


def _render_board(
    board: AprilTagBoardSpec,
    cam_T_board: np.ndarray,
    intrinsics: Intrinsics,
) -> np.ndarray:
    canvas_hw: np.ndarray = np.full((intrinsics.height, intrinsics.width), 255, dtype=np.uint8)
    rotation_vector: np.ndarray = cv2.Rodrigues(cam_T_board[:3, :3])[0]
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_36h11)
    marker_side_px: int = 256
    source_corners_px: np.ndarray = np.asarray(
        [
            [marker_side_px - 1.0, 0.0],
            [marker_side_px - 1.0, marker_side_px - 1.0],
            [0.0, marker_side_px - 1.0],
            [0.0, 0.0],
        ],
        dtype=np.float32,
    )
    for tag_id in sorted(board.tag_ids):
        marker_hw: np.ndarray = cv2.aruco.generateImageMarker(dictionary, tag_id, marker_side_px)
        corners_px: np.ndarray = cv2.projectPoints(
            board.tag_corners_board(tag_id),
            rotation_vector,
            cam_T_board[:3, 3],
            intrinsics.k_matrix,
            None,
        )[0].reshape(4, 2)
        homography_3x3: np.ndarray = cv2.getPerspectiveTransform(source_corners_px, corners_px.astype(np.float32))
        warped_hw: np.ndarray = cv2.warpPerspective(
            marker_hw,
            homography_3x3,
            (intrinsics.width, intrinsics.height),
            flags=cv2.INTER_NEAREST,
            borderValue=255,
        )
        canvas_hw = np.minimum(canvas_hw, warped_hw)
    return canvas_hw


def test_cv2_render_to_kornia_decode_to_pose_recovery_closed_loop() -> None:
    """Rendered board pixels recover print rotation and the known camera pose."""
    reference: AprilTagBoardSpec = AprilTagBoardSpec.makerworld_6x6().scaled(1.6)
    printed: AprilTagBoardSpec = reference
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=905.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )
    facing_camera: np.ndarray = np.diag(np.asarray([1.0, -1.0, -1.0], dtype=np.float64))
    expected_cam_T_board: np.ndarray = _transform(
        facing_camera @ _rotx(np.deg2rad(8.0)) @ _roty(np.deg2rad(-10.0)) @ _rotz(np.deg2rad(4.0)),
        (0.015, -0.012, 0.58),
    )
    image_hw: np.ndarray = _render_board(printed, expected_cam_T_board, intrinsics)

    detections: CameraDetections = detect_tags(
        image_hw,
        make_decoder(reference.family, intrinsics.width, intrinsics.height),
        reference,
        label="synthetic",
    )
    resolved_rotation: int | None = resolve_tag_rotation(detections, reference, intrinsics)
    solve: BoardPoseSolve | None = solve_board_pose(
        detections,
        replace(reference, tag_rotation_deg=resolved_rotation),  # type: ignore[arg-type]
        intrinsics,
    )

    assert len(detections.tag_ids) >= 8
    assert resolved_rotation == 0
    assert solve is not None
    assert solve.reproj_rmse_px <= 3.0
    assert np.linalg.norm(solve.cam_T_board[:3, 3] - expected_cam_T_board[:3, 3]) < 0.005
    assert rotation_error_deg(solve.cam_T_board[:3, :3], expected_cam_T_board[:3, :3]) < 0.5


def test_wrong_rotation_sweep_recovers_corner_correspondence() -> None:
    """Multi-tag geometry rejects three wrong print-corner hypotheses."""
    reference: AprilTagBoardSpec = AprilTagBoardSpec.makerworld_6x6().scaled(1.6)
    printed: AprilTagBoardSpec = replace(reference, tag_rotation_deg=270)
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=905.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )
    expected_cam_T_board: np.ndarray = _transform(
        _rotx(np.deg2rad(12.0)) @ _roty(np.deg2rad(-7.0)),
        (0.01, -0.02, 0.55),
    )
    tag_ids: list[int] = sorted(printed.tag_ids)
    object_points_m: np.ndarray = np.vstack([printed.tag_corners_board(tag_id) for tag_id in tag_ids])
    projected_px: np.ndarray = cv2.projectPoints(
        object_points_m,
        cv2.Rodrigues(expected_cam_T_board[:3, :3])[0],
        expected_cam_T_board[:3, 3],
        intrinsics.k_matrix,
        None,
    )[0].reshape(len(tag_ids), 4, 2)
    detections: CameraDetections = CameraDetections("synthetic", tag_ids, projected_px)

    assert resolve_tag_rotation(detections, reference, intrinsics) == 270


def test_detection_quality_gates_report_stable_rejection_reasons() -> None:
    """Only board IDs with acceptable hamming and decision margin survive."""
    corners_px: list[list[float]] = [[4.0, 4.0], [4.0, 8.0], [0.0, 8.0], [0.0, 4.0]]

    class FakeDecoder:
        def clear(self) -> None:
            pass

        def decode(self, _gray_hw1: np.ndarray) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(id=7, hamming=0, decision_margin=30.0, quad=SimpleNamespace(corners=corners_px)),
                SimpleNamespace(id=99, hamming=0, decision_margin=30.0, quad=SimpleNamespace(corners=corners_px)),
                SimpleNamespace(id=8, hamming=2, decision_margin=30.0, quad=SimpleNamespace(corners=corners_px)),
                SimpleNamespace(id=9, hamming=0, decision_margin=19.9, quad=SimpleNamespace(corners=corners_px)),
            ]

    detections: CameraDetections = detect_tags(
        np.full((12, 12), 255, dtype=np.uint8),
        FakeDecoder(),
        AprilTagBoardSpec.makerworld_6x6(),
    )

    assert detections.tag_ids == [7]
    assert detections.raw_count == 4
    assert detections.rejected_counts == {"not_on_board": 1, "hamming": 1, "decision_margin": 1}


def test_decoder_registry_isolated_by_node_and_resolution() -> None:
    """Stateful kornia decoders are never shared across nodes or resolutions."""
    registry: DecoderRegistry = DecoderRegistry()

    first = registry.get("phone-a", "tag36_h11", 640, 480)

    assert registry.get("phone-a", "tag36_h11", 640, 480) is first
    assert registry.get("phone-b", "tag36_h11", 640, 480) is not first
    assert registry.get("phone-a", "tag36_h11", 1280, 720) is not first


def test_pose_convergence_freezes_stable_noisy_window_and_stops_accumulating() -> None:
    """Stable candidates freeze once; later frames cannot move or grow the fusion."""
    convergence: PoseConvergence = PoseConvergence(
        min_solves=4,
        window_size=4,
        max_translation_spread_m=0.005,
        max_rotation_spread_deg=0.5,
    )
    offsets_m: list[float] = [-0.001, 0.001, -0.0005, 0.0005]
    snapshot: PoseConvergenceSnapshot | None = None
    for index, offset_m in enumerate(offsets_m):
        candidate: np.ndarray = _transform(_rotz(np.deg2rad(offset_m * 100.0)), (1.0 + offset_m, 2.0, 3.0))
        snapshot = convergence.add(candidate, n_tags=12, reproj_rmse_px=0.4 + 0.1 * index)

    assert snapshot is not None
    assert snapshot.state == "frozen"
    assert snapshot.accepted_count == 4
    assert snapshot.spread.translation_m <= 0.005
    assert snapshot.spread.rotation_deg <= 0.5
    assert snapshot.residuals.count == 4
    frozen_pose: np.ndarray = snapshot.pose.copy()  # type: ignore[union-attr]

    outlier: np.ndarray = _transform(_rotz(1.0), (100.0, 0.0, 0.0))
    unchanged: PoseConvergenceSnapshot = convergence.add(outlier, n_tags=1, reproj_rmse_px=2.0)
    convergence.reject("pose_pair_timeout")

    assert unchanged.accepted_count == 4
    np.testing.assert_allclose(unchanged.pose, frozen_pose)
    assert convergence.snapshot().rejected_counts == {}


def test_weighted_fusion_and_arkit_anchor_recover_known_transforms() -> None:
    """Pose weights bias the mean and the ARKit composition closes algebraically."""
    pose_a: np.ndarray = _transform(np.eye(3, dtype=np.float64), (0.0, 0.0, 0.0))
    pose_b: np.ndarray = _transform(_rotz(0.2), (1.0, 0.0, 0.0))
    fused: np.ndarray = fuse_poses([pose_a, pose_b], [9.0, 1.0])
    np.testing.assert_allclose(fused[:3, 3], [0.1, 0.0, 0.0])
    np.testing.assert_allclose(fused[:3, :3].T @ fused[:3, :3], np.eye(3), atol=1e-12)

    expected_anchor: np.ndarray = _transform(_rotz(0.3), (1.0, 2.0, 3.0))
    vioworld_T_cam: np.ndarray = _transform(_roty(-0.2), (0.2, 0.1, -0.3))
    world_T_cam: np.ndarray = expected_anchor @ vioworld_T_cam
    cam_T_board: np.ndarray = np.linalg.inv(world_T_cam)

    np.testing.assert_allclose(
        world_T_vioworld_from_arkit(cam_T_board, vioworld_T_cam),
        expected_anchor,
        atol=1e-12,
    )


def test_near_frontal_ambiguous_pose_is_rejected_oblique_accepted() -> None:
    """The IPPE mirror ambiguity rejects near-frontal single-tag solves."""
    board: AprilTagBoardSpec = AprilTagBoardSpec.makerworld_6x6().scaled(1.6)
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=900.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )
    facing_camera: np.ndarray = np.diag(np.asarray([1.0, -1.0, -1.0], dtype=np.float64))

    def synthetic_detections(cam_T_board: np.ndarray, tag_ids: list[int]) -> CameraDetections:
        corners_px: list[np.ndarray] = []
        rotation_vector: np.ndarray = cv2.Rodrigues(cam_T_board[:3, :3])[0]
        for tag_id in tag_ids:
            projected: np.ndarray = cv2.projectPoints(
                board.tag_corners_board(tag_id),
                rotation_vector,
                cam_T_board[:3, 3],
                np.asarray(intrinsics.k_matrix, dtype=np.float64),
                None,
            )[0].reshape(-1, 2)
            # Half-pixel corner noise keeps the mirror pose plausible near frontal.
            rng: np.random.Generator = np.random.default_rng(tag_id)
            corners_px.append(projected + rng.uniform(-0.5, 0.5, size=projected.shape))
        return CameraDetections(
            label="synthetic",
            tag_ids=tag_ids,
            corners_px=np.stack(corners_px, axis=0),
            rejected_counts={},
        )

    # One tag viewed almost frontally: both IPPE solutions reproject well.
    frontal_cam_T_board: np.ndarray = _transform(
        facing_camera @ _rotx(np.deg2rad(1.0)), (0.0, 0.0, 0.6)
    )
    frontal: BoardPoseSolve | None = solve_board_pose(
        synthetic_detections(frontal_cam_T_board, [14]), board, intrinsics
    )
    assert frontal is None

    # The same tag at strong obliquity discriminates the mirror pose.
    oblique_cam_T_board: np.ndarray = _transform(
        facing_camera @ _rotx(np.deg2rad(35.0)), (0.0, 0.0, 0.6)
    )
    oblique: BoardPoseSolve | None = solve_board_pose(
        synthetic_detections(oblique_cam_T_board, [14]), board, intrinsics
    )
    assert oblique is not None
    assert np.linalg.norm(oblique.cam_T_board[:3, 3] - oblique_cam_T_board[:3, 3]) < 0.02

    # A prior pose breaks the frontal tie instead of rejecting the frame.
    disambiguated: BoardPoseSolve | None = solve_board_pose(
        synthetic_detections(frontal_cam_T_board, [14]),
        board,
        intrinsics,
        prior_cam_T_board=frontal_cam_T_board,
    )
    assert disambiguated is not None
    assert rotation_error_deg(
        disambiguated.cam_T_board[:3, :3], frontal_cam_T_board[:3, :3]
    ) < 5.0

    unusable_depth: BoardPoseSolve | None = solve_board_pose(
        synthetic_detections(frontal_cam_T_board, [14]),
        board,
        intrinsics,
        prior_cam_T_board=frontal_cam_T_board,
        depth_probe=lambda _candidate: None,
    )
    assert unusable_depth is not None

    vetoed_depth: BoardPoseSolve | None = solve_board_pose(
        synthetic_detections(frontal_cam_T_board, [14]),
        board,
        intrinsics,
        prior_cam_T_board=frontal_cam_T_board,
        depth_probe=lambda _candidate: 0.101,
    )
    assert vetoed_depth is None


def test_near_frontal_depth_probe_selects_true_mirror_pose() -> None:
    """Registered corner depths disambiguate a near-frontal IPPE solve."""
    board: AprilTagBoardSpec = AprilTagBoardSpec.makerworld_6x6().scaled(1.6)
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=900.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )
    facing_camera: np.ndarray = np.diag(np.asarray([1.0, -1.0, -1.0], dtype=np.float64))
    true_cam_T_board: np.ndarray = _transform(
        facing_camera @ _rotx(np.deg2rad(3.0)), (0.0, 0.0, 0.6)
    )
    tag_ids: list[int] = [14, 15, 20, 21]
    object_points_m: np.ndarray = np.vstack(
        [board.tag_corners_board(tag_id) for tag_id in tag_ids]
    )
    rotation_vector: np.ndarray = cv2.Rodrigues(true_cam_T_board[:3, :3])[0]
    corners_px: list[np.ndarray] = []
    for tag_id in tag_ids:
        projected_px: np.ndarray = cv2.projectPoints(
            board.tag_corners_board(tag_id),
            rotation_vector,
            true_cam_T_board[:3, 3],
            np.asarray(intrinsics.k_matrix, dtype=np.float64),
            None,
        )[0].reshape(-1, 2)
        rng: np.random.Generator = np.random.default_rng(tag_id)
        corners_px.append(projected_px + rng.uniform(-0.5, 0.5, size=projected_px.shape))
    detections: CameraDetections = CameraDetections(
        label="synthetic-depth",
        tag_ids=tag_ids,
        corners_px=np.stack(corners_px),
        rejected_counts={},
    )
    true_points_camera_m: np.ndarray = (
        true_cam_T_board
        @ np.column_stack((object_points_m, np.ones(len(object_points_m)))).T
    ).T
    depth_width: int = 320
    depth_height: int = 180
    row_stride_bytes: int = depth_width * 2 + 8
    unit_scale: float = 0.001
    invalid_value: int = 65_535
    padded_depth_hw: np.ndarray = np.full(
        (depth_height, row_stride_bytes // 2), invalid_value, dtype="<u2"
    )
    depth_pixels_xy: np.ndarray = np.rint(
        detections.corners_px.reshape(-1, 2) * np.asarray([0.25, 0.25])
    ).astype(np.int64)
    for index, (depth_x, depth_y) in enumerate(depth_pixels_xy):
        padded_depth_hw[depth_y, depth_x] = round(
            true_points_camera_m[index, 2] / unit_scale
        )
    for depth_x, depth_y in depth_pixels_xy[:4]:
        padded_depth_hw[depth_y, depth_x] = invalid_value
    depth_data: bytes = padded_depth_hw.tobytes()

    def depth_probe(candidate_cam_T_board: np.ndarray) -> float | None:
        depth_padded_hw: np.ndarray = np.frombuffer(depth_data, dtype="<u2").reshape(
            depth_height, row_stride_bytes // 2
        )
        candidate_points_camera_m: np.ndarray = (
            candidate_cam_T_board
            @ np.column_stack((object_points_m, np.ones(len(object_points_m)))).T
        ).T
        residuals_m: list[float] = []
        for index, (depth_x, depth_y) in enumerate(depth_pixels_xy):
            measured_value: int = int(depth_padded_hw[depth_y, depth_x])
            if measured_value == 0 or measured_value == invalid_value:
                continue
            residuals_m.append(
                abs(candidate_points_camera_m[index, 2] - measured_value * unit_scale)
            )
        return float(np.median(residuals_m)) if len(residuals_m) >= 8 else None

    solved: BoardPoseSolve | None = solve_board_pose(
        detections,
        board,
        intrinsics,
        depth_probe=depth_probe,
    )

    assert solved is not None
    assert np.linalg.norm(solved.cam_T_board[:3, 3] - true_cam_T_board[:3, 3]) < 0.02
    assert rotation_error_deg(solved.cam_T_board[:3, :3], true_cam_T_board[:3, :3]) < 5.0


def test_pose_convergence_freezes_on_consensus_despite_mirror_outliers() -> None:
    """A minority of mirror-flip poses inside the window cannot block freezing."""
    convergence: PoseConvergence = PoseConvergence(
        min_solves=4,
        window_size=6,
        max_translation_spread_m=0.02,
        max_rotation_spread_deg=1.5,
    )
    consensus_pose = lambda offset_m: _transform(  # noqa: E731
        _rotz(np.deg2rad(0.05)), (1.0 + offset_m, 2.0, 3.0)
    )
    flipped: np.ndarray = _transform(_rotx(np.deg2rad(30.0)), (1.4, 2.2, 2.5))

    snapshot: PoseConvergenceSnapshot | None = None
    sequence: list[np.ndarray] = [
        consensus_pose(-0.002),
        flipped,
        consensus_pose(0.001),
        consensus_pose(0.002),
        flipped,
        consensus_pose(-0.001),
    ]
    for candidate in sequence:
        snapshot = convergence.add(candidate, n_tags=10, reproj_rmse_px=0.3)

    assert snapshot is not None
    assert snapshot.state == "frozen"
    # The frozen pose fuses only the consensus cluster, not the flips.
    assert np.linalg.norm(snapshot.pose[:3, 3] - np.asarray([1.0, 2.0, 3.0])) < 0.01  # type: ignore[index]
