"""Coordinator-side live spatial alignment tests."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
import pytest
import rerun as rr
from simplecv.camera_parameters import Intrinsics

import iphone_rerun.alignment as alignment_module
from iphone_rerun.alignment import (
    AlignmentArtifact,
    AlignmentConfig,
    AlignmentCoordinator,
    AlignmentFrameObservation,
    AlignmentFreeze,
    AlignmentProjection,
    cam_T_rig_from_calibration,
    load_alignment,
)
from iphone_rerun.alignment_report import format_alignment_report
from iphone_rerun.apriltag.detect import CameraDetections
from iphone_rerun.apriltag.frames import DecodedVideoFrame
from iphone_rerun.apriltag.solve import BoardPoseSolve
from iphone_rerun.board import AprilTagBoardSpec
from iphone_rerun.camera_geometry import quaternion_rotation_matrix
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.samples import ArkitPoseEvent, CalibrationEvent, DepthSampleEvent
from iphone_rerun.streams import CameraMode
from support import FakeRecording, calibration_event, depth_event, fake_logger, pose_event


class RecordingAlignmentSink:
    """Inspect alignment freeze callbacks without a Rerun dependency."""

    def __init__(self) -> None:
        self.freezes: list[AlignmentFreeze] = []

    def on_alignment_freeze(self, freeze: AlignmentFreeze) -> None:
        self.freezes.append(freeze)


def _pose_matrix(pose: ArkitPoseEvent) -> np.ndarray:
    transform_4x4: np.ndarray = np.eye(4, dtype=np.float64)
    transform_4x4[:3, :3] = quaternion_rotation_matrix(pose.quaternion_xyzw)
    transform_4x4[:3, 3] = pose.translation
    return transform_4x4


def _solve_for_anchor(anchor: np.ndarray, pose: ArkitPoseEvent) -> BoardPoseSolve:
    rub_T_rdf: np.ndarray = np.diag(np.asarray([1.0, -1.0, -1.0, 1.0], dtype=np.float64))
    rub_T_board: np.ndarray = np.linalg.inv(anchor @ _pose_matrix(pose))
    rdf_T_board: np.ndarray = rub_T_rdf @ rub_T_board
    return BoardPoseSolve(cam_T_board=rdf_T_board, reproj_rmse_px=0.25, n_tags=12)


def test_fresh_arkit_depth_probe_honors_stride_and_invalid_pixels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh registered depth scores board corners across padded rows."""
    coordinator: AlignmentCoordinator = AlignmentCoordinator(
        config=AlignmentConfig(tag_rotation_deg=0, min_solves=1, window_size=1)
    )
    timestamp_ns: int = 10_000_000_000
    coordinator.observe_pose(
        pose_event(
            timestamp_ns=timestamp_ns,
            intrinsics=(900.0, 900.0, 640.0, 360.0),
        )
    )
    board: AprilTagBoardSpec = coordinator.board
    true_cam_T_board: np.ndarray = np.eye(4, dtype=np.float64)
    true_cam_T_board[:3, :3] = np.diag([1.0, -1.0, -1.0])
    true_cam_T_board[2, 3] = 0.6
    tag_ids: list[int] = [14, 15, 20]
    object_points_m: np.ndarray = np.vstack(
        [board.tag_corners_board(tag_id) for tag_id in tag_ids]
    )
    rotation_vector: np.ndarray = cv2.Rodrigues(true_cam_T_board[:3, :3])[0]
    corners_px: np.ndarray = np.stack(
        [
            cv2.projectPoints(
                board.tag_corners_board(tag_id),
                rotation_vector,
                true_cam_T_board[:3, 3],
                np.asarray(
                    [[900.0, 0.0, 640.0], [0.0, 900.0, 360.0], [0.0, 0.0, 1.0]],
                    dtype=np.float64,
                ),
                None,
            )[0].reshape(4, 2)
            for tag_id in tag_ids
        ]
    )
    detections: CameraDetections = CameraDetections(
        label="synthetic-depth",
        tag_ids=tag_ids,
        corners_px=corners_px,
    )
    depth_width: int = 320
    depth_height: int = 180
    row_stride_bytes: int = depth_width * 2 + 12
    invalid_value: int = 65_535
    padded_depth_hw: np.ndarray = np.full(
        (depth_height, row_stride_bytes // 2), invalid_value, dtype="<u2"
    )
    true_points_camera_m: np.ndarray = (
        true_cam_T_board
        @ np.column_stack((object_points_m, np.ones(len(object_points_m)))).T
    ).T
    depth_pixels_xy: np.ndarray = np.rint(
        corners_px.reshape(-1, 2) * np.asarray([0.25, 0.25])
    ).astype(np.int64)
    for index, (depth_x, depth_y) in enumerate(depth_pixels_xy):
        padded_depth_hw[depth_y, depth_x] = round(true_points_camera_m[index, 2] / 0.001)
    padded_depth_hw[depth_pixels_xy[0, 1], depth_pixels_xy[0, 0]] = invalid_value
    padded_depth_hw[depth_pixels_xy[1, 1], depth_pixels_xy[1, 0]] = 0
    depth: DepthSampleEvent = replace(
        depth_event(width=depth_width, height=depth_height, timestamp_ns=timestamp_ns),
        row_stride_bytes=row_stride_bytes,
        invalid_value=invalid_value,
        data=padded_depth_hw.tobytes(),
    )
    coordinator.observe_depth(depth)
    measured_residuals_m: list[float] = []

    def fake_solve_board_pose(
        observed: CameraDetections,
        observed_board: AprilTagBoardSpec,
        _intrinsics: Intrinsics,
        *,
        max_reproj_rmse_px: float,
        prior_cam_T_board: np.ndarray | None,
        depth_probe: Callable[[np.ndarray], float | None] | None,
    ) -> BoardPoseSolve:
        assert observed is detections
        assert observed_board is board
        assert max_reproj_rmse_px == 3.0
        assert prior_cam_T_board is None
        assert depth_probe is not None
        residual_m: float | None = depth_probe(true_cam_T_board)
        assert residual_m is not None
        measured_residuals_m.append(residual_m)
        return BoardPoseSolve(cam_T_board=true_cam_T_board, reproj_rmse_px=0.2, n_tags=3)

    monkeypatch.setattr(alignment_module, "detect_tags", lambda *_args, **_kwargs: detections)
    monkeypatch.setattr(alignment_module, "solve_board_pose", fake_solve_board_pose)
    frame: DecodedVideoFrame = DecodedVideoFrame(
        node_id="synthetic-cam",
        stream_id="video/wide",
        stream_epoch=1,
        capture_id=1,
        source_timestamp_ns=timestamp_ns,
        gray_hw=np.zeros((720, 1280), dtype=np.uint8),
    )

    coordinator._process_frame(frame, CameraMode.ARKIT)

    assert measured_residuals_m == pytest.approx([0.0], abs=0.00051)


def test_stale_arkit_depth_preserves_ambiguous_solve_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Depth more than 250 ms from video is not offered to the pose solver."""
    coordinator: AlignmentCoordinator = AlignmentCoordinator(
        config=AlignmentConfig(tag_rotation_deg=0)
    )
    frame_timestamp_ns: int = 10_000_000_000
    coordinator.observe_pose(
        pose_event(
            timestamp_ns=frame_timestamp_ns,
            intrinsics=(900.0, 900.0, 640.0, 360.0),
        )
    )
    coordinator.observe_depth(depth_event(timestamp_ns=frame_timestamp_ns - 250_000_001))
    detections: CameraDetections = CameraDetections(
        label="stale-depth",
        tag_ids=[14],
        corners_px=np.asarray(
            [[[650.0, 350.0], [650.0, 370.0], [630.0, 370.0], [630.0, 350.0]]],
            dtype=np.float64,
        ),
    )

    def reject_ambiguous_solve(
        _observed: CameraDetections,
        _board: AprilTagBoardSpec,
        _intrinsics: Intrinsics,
        *,
        max_reproj_rmse_px: float,
        prior_cam_T_board: np.ndarray | None,
        depth_probe: Callable[[np.ndarray], float | None] | None,
    ) -> None:
        assert max_reproj_rmse_px == 3.0
        assert prior_cam_T_board is None
        assert depth_probe is None
        return None

    monkeypatch.setattr(alignment_module, "detect_tags", lambda *_args, **_kwargs: detections)
    monkeypatch.setattr(alignment_module, "solve_board_pose", reject_ambiguous_solve)
    frame: DecodedVideoFrame = DecodedVideoFrame(
        node_id="synthetic-cam",
        stream_id="video/wide",
        stream_epoch=1,
        capture_id=1,
        source_timestamp_ns=frame_timestamp_ns,
        gray_hw=np.zeros((720, 1280), dtype=np.uint8),
    )

    coordinator._process_frame(frame, CameraMode.ARKIT)

    snapshot = coordinator.snapshot("synthetic-cam", "wide")
    assert snapshot is not None
    assert snapshot.rejected_counts == {"solve_or_reprojection_gate": 1}


def test_arkit_pairing_recovers_anchor_freezes_and_persists_report(tmp_path: Path) -> None:
    """Nearest VIO samples within 50 ms produce one immutable persisted anchor."""
    sink: RecordingAlignmentSink = RecordingAlignmentSink()
    coordinator: AlignmentCoordinator = AlignmentCoordinator(
        config=AlignmentConfig(min_solves=2, window_size=2),
        artifact_root=tmp_path,
        sink=sink,
    )
    coordinator.start_capture("capture-1")
    first_pose: ArkitPoseEvent = replace(
        pose_event(timestamp_ns=1_000_000_000),
        translation=(0.1, 0.2, 0.3),
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
    )
    second_pose: ArkitPoseEvent = replace(
        first_pose,
        sequence=2,
        capture_id=2,
        source_timestamp_ns=1_040_000_000,
        translation=(0.11, 0.2, 0.3),
    )
    coordinator.observe_pose(first_pose)
    coordinator.observe_pose(second_pose)
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=900.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )
    expected_anchor: np.ndarray = np.eye(4, dtype=np.float64)
    expected_anchor[:3, 3] = (1.0, 2.0, 3.0)

    first = coordinator.accept_solve(
        node_id="synthetic-cam",
        lens="wide",
        mode=CameraMode.ARKIT,
        solve=_solve_for_anchor(expected_anchor, first_pose),
        intrinsics=intrinsics,
        source_timestamp_ns=1_000_000_000,
    )
    frozen = coordinator.accept_solve(
        node_id="synthetic-cam",
        lens="wide",
        mode=CameraMode.ARKIT,
        solve=_solve_for_anchor(expected_anchor, second_pose),
        intrinsics=intrinsics,
        source_timestamp_ns=1_040_000_000,
    )

    assert first.state == "converging"
    assert frozen.state == "frozen"
    assert len(sink.freezes) == 1
    np.testing.assert_allclose(sink.freezes[0].frozen_transform, expected_anchor, atol=1e-12)
    np.testing.assert_allclose(
        sink.freezes[0].world_T_rig_at_freeze,
        expected_anchor @ _pose_matrix(second_pose),
        atol=1e-12,
    )
    report: AlignmentArtifact = load_alignment(tmp_path / "capture-1" / "alignment.json")
    assert report.schema_version == "iphone-rerun-alignment:v1"
    assert report.nodes[0].node_id == "synthetic-cam"
    assert report.nodes[0].n_solves == 2
    assert report.nodes[0].state == "frozen"
    formatted: str = format_alignment_report(report)
    assert "capture: capture-1" in formatted
    assert "synthetic-cam [wide, arkit-rgb]: frozen" in formatted


def test_arkit_pairing_rejects_pose_more_than_50ms_away(tmp_path: Path) -> None:
    """A solve cannot anchor against a temporally remote VIO sample."""
    coordinator: AlignmentCoordinator = AlignmentCoordinator(
        config=AlignmentConfig(min_solves=1, window_size=1),
        artifact_root=tmp_path,
    )
    coordinator.start_capture("capture-2")
    pose: ArkitPoseEvent = replace(
        pose_event(timestamp_ns=1_000_000_000),
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
    )
    coordinator.observe_pose(pose)
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=900.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )

    snapshot = coordinator.accept_solve(
        node_id=pose.node_id,
        lens="wide",
        mode=CameraMode.ARKIT,
        solve=_solve_for_anchor(np.eye(4), pose),
        intrinsics=intrinsics,
        source_timestamp_ns=1_050_000_001,
    )

    assert snapshot.state == "searching"
    assert snapshot.rejected_counts == {"pose_pair_timeout": 1}


def test_dual_lens_extrinsics_recover_rig_pose_and_pairwise_distance(tmp_path: Path) -> None:
    """Camera solves map through camera-from-rig before persisted rig comparison."""
    coordinator: AlignmentCoordinator = AlignmentCoordinator(
        config=AlignmentConfig(min_solves=1, window_size=1),
        artifact_root=tmp_path,
    )
    coordinator.start_capture("dual-capture")
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=900.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )
    cam_T_rig: np.ndarray = np.eye(4, dtype=np.float64)
    cam_T_rig[0, 3] = 0.014
    expected_first: np.ndarray = np.eye(4, dtype=np.float64)
    expected_first[:3, 3] = (1.0, 0.0, 0.0)
    expected_second: np.ndarray = np.eye(4, dtype=np.float64)
    expected_second[:3, 3] = (1.3, 0.4, 0.0)
    rub_t_rdf: np.ndarray = np.diag([1.0, -1.0, -1.0, 1.0])

    for node_id, expected in (("phone-a", expected_first), ("phone-b", expected_second)):
        rub_T_board: np.ndarray = cam_T_rig @ np.linalg.inv(expected)
        solve: BoardPoseSolve = BoardPoseSolve(
            cam_T_board=rub_t_rdf @ rub_T_board,
            reproj_rmse_px=0.4,
            n_tags=8,
        )
        snapshot = coordinator.accept_solve(
            node_id=node_id,
            lens="ultrawide",
            mode=CameraMode.DUAL,
            solve=solve,
            intrinsics=intrinsics,
            source_timestamp_ns=123,
            cam_T_rig=cam_T_rig,
        )
        assert snapshot.state == "frozen"
        np.testing.assert_allclose(snapshot.pose, expected, atol=1e-12)

    artifact: AlignmentArtifact = load_alignment(
        tmp_path / "dual-capture" / "alignment.json"
    )
    assert len(artifact.nodes) == 2
    assert artifact.nodes[0].intrinsics is not None
    assert artifact.nodes[0].intrinsics.camera_conventions == "RDF"
    assert artifact.pairwise_node_distances[0].translation_m == np.hypot(0.3, 0.4)


def test_wire_dual_extrinsics_are_inverted_to_camera_from_rig() -> None:
    """The column-major wire rig-from-camera transform is inverted for solving."""
    calibration: CalibrationEvent = calibration_event()
    cam_T_rig: np.ndarray | None = cam_T_rig_from_calibration(calibration)

    assert cam_T_rig is not None
    assert cam_T_rig[0, 3] == 0.014


def test_logger_rebases_arkit_and_logs_dual_alignment_only_once() -> None:
    """Frozen anchors compose future ARKit poses while dual rigs stay temporal-static."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    pose: ArkitPoseEvent = pose_event(timestamp_ns=1_000_000_000)
    logger.log_pose(pose)
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=900.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )
    solve: BoardPoseSolve = BoardPoseSolve(
        cam_T_board=np.eye(4, dtype=np.float64),
        reproj_rmse_px=0.2,
        n_tags=10,
    )
    anchor: np.ndarray = np.eye(4, dtype=np.float64)
    anchor[0, 3] = 10.0
    arkit_freeze: AlignmentFreeze = AlignmentFreeze(
        node_id=pose.node_id,
        lens="wide",
        mode=CameraMode.ARKIT,
        frozen_transform=anchor,
        world_T_rig_at_freeze=anchor @ _pose_matrix(pose),
        source_timestamp_ns=pose.source_timestamp_ns,
        paired_pose_timestamp_ns=pose.source_timestamp_ns,
        intrinsics=intrinsics,
        solve=solve,
    )
    logger.on_alignment_freeze(arkit_freeze)
    logger.log_pose(replace(pose, sequence=2, source_timestamp_ns=2_000_000_000, translation=(2.0, 2.0, 3.0)))
    arkit_transforms: list[rr.Transform3D] = [
        archetype
        for path, archetype, _static in recording.logs
        if path == "world/rig_00" and isinstance(archetype, rr.Transform3D)
    ]
    assert arkit_transforms[-1].translation.as_arrow_array().to_pylist()[0] == [12.0, 2.0, 3.0]

    dual_transform: np.ndarray = np.eye(4, dtype=np.float64)
    dual_transform[1, 3] = 4.0
    dual_freeze: AlignmentFreeze = replace(
        arkit_freeze,
        node_id="dual-phone",
        mode=CameraMode.DUAL,
        frozen_transform=dual_transform,
        world_T_rig_at_freeze=dual_transform,
        paired_pose_timestamp_ns=None,
    )
    logger.on_alignment_freeze(dual_freeze)
    logger.on_alignment_freeze(dual_freeze)
    dual_logs: list[rr.Transform3D] = [
        archetype
        for path, archetype, _static in recording.logs
        if path == "world/rig_01" and isinstance(archetype, rr.Transform3D)
    ]
    assert len(dual_logs) == 1
    assert dual_logs[0].translation.as_arrow_array().to_pylist()[0] == [0.0, 4.0, 0.0]


def test_alignment_viz_logs_board_detection_and_projection_paths() -> None:
    """Operator QA geometry remains under the rig pinhole and shared board."""
    logger: VideoLogger
    recording: FakeRecording
    logger, recording = fake_logger()
    board: AprilTagBoardSpec = AprilTagBoardSpec.single_tag(0, 0.0256)
    logger.on_alignment_board(board)
    frame: DecodedVideoFrame = DecodedVideoFrame(
        node_id="phone",
        stream_id="video/wide",
        stream_epoch=1,
        capture_id=1,
        source_timestamp_ns=1,
        gray_hw=np.zeros((720, 1280), dtype=np.uint8),
    )
    corners_px: np.ndarray = np.asarray(
        [[[700.0, 300.0], [700.0, 420.0], [580.0, 420.0], [580.0, 300.0]]],
        dtype=np.float64,
    )
    observation: AlignmentFrameObservation = AlignmentFrameObservation(
        frame=frame,
        lens="wide",
        mode=CameraMode.DUAL,
        detections=CameraDetections(label="phone", tag_ids=[0], corners_px=corners_px),
    )
    logger.on_alignment_detections(observation)
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=900.0,
        fl_y=900.0,
        cx=640.0,
        cy=360.0,
        width=1280,
        height=720,
    )
    cam_T_board: np.ndarray = np.eye(4, dtype=np.float64)
    cam_T_board[2, 3] = 0.5
    logger.on_alignment_projection(
        AlignmentProjection(
            frame=frame,
            lens="wide",
            mode=CameraMode.DUAL,
            board=board,
            intrinsics=intrinsics,
            solve=BoardPoseSolve(cam_T_board=cam_T_board, reproj_rmse_px=0.1, n_tags=1),
        )
    )

    paths: list[str] = [path for path, _archetype, _static in recording.logs]
    assert "world/board/outline" in paths
    assert "world/board/axes" in paths
    assert "world/rig_00/cam_00/pinhole/tags" in paths
    assert "world/rig_00/cam_00/pinhole/tag_corners" in paths
    assert "world/rig_00/cam_00/pinhole/board_projection" in paths
    assert "world/rig_00/cam_00/pinhole/board_axes" in paths
