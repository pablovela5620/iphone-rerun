"""Hardware-free, real-transport synthetic alignment scenario."""

import asyncio
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

import numpy as np
from jaxtyping import Float, UInt8
from numpy import ndarray
from simplecv.camera_parameters import Intrinsics

from iphone_rerun.alignment import (
    RUB_T_RDF,
    AlignmentArtifact,
    AlignmentConfig,
    AlignmentCoordinator,
    load_alignment,
)
from iphone_rerun.apriltag.solve import rotation_error_deg
from iphone_rerun.board import AprilTagBoardSpec
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.samples import (
    ArkitPoseEvent,
    CalibrationEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.server import CoordinatorServer
from iphone_rerun.streams import CameraMode
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples_from_frames
from iphone_rerun.synthetic_board import render_board
from iphone_rerun.synthetic_client import SyntheticNode

Mat4: TypeAlias = Float[ndarray, "4 4"]


@dataclass(frozen=True, slots=True)
class SyntheticAlignmentGeometry:
    """Known image and tracking geometry for one synthetic node."""

    node_id: str
    """Stable protocol node identity."""
    camera: CameraMode
    """Coordinator capture mode exercised by this node."""
    cam_T_board_rdf: Mat4
    """OpenCV-RDF camera-from-board transform used to render the image."""
    world_T_rig: Mat4
    """Expected board-world-from-rig transform recovered by alignment."""
    vioworld_T_cam: Mat4 | None
    """ARKit-local camera pose, or ``None`` for a static calibrated rig."""
    obliquity_deg: float
    """Board tilt from a frontal view, documented for ambiguity-gate health."""


@dataclass(frozen=True, slots=True)
class PoseError:
    """Recovered transform error against one synthetic ground truth."""

    translation_m: float
    """Euclidean origin error in metres."""
    rotation_deg: float
    """Geodesic orientation error in degrees."""


@dataclass(frozen=True, slots=True)
class SyntheticAlignmentResult:
    """Artifacts and measured errors from a complete synthetic alignment run."""

    rrd_path: Path
    """Shared Rerun recording containing every synthetic node."""
    alignment_path: Path
    """Copied top-level alignment JSON artifact."""
    artifact: AlignmentArtifact
    """Validated in-memory alignment artifact."""
    ground_truth_by_node: dict[str, Mat4]
    """Expected board-world transforms keyed by node identity."""
    pose_errors_by_node: dict[str, PoseError]
    """Recovered translation and rotation errors keyed by node identity."""
    expected_pairwise_distance_m: float
    """Distance between the two expected rig origins."""
    recovered_pairwise_distance_m: float
    """Distance persisted by the coordinator for the two frozen rigs."""
    elapsed_seconds: float
    """Wall-clock time from server start through both freezes."""


def alignment_geometries() -> tuple[SyntheticAlignmentGeometry, SyntheticAlignmentGeometry]:
    """Return the documented dual and ARKit camera geometry used by the demo.

    The dual node views the board at 28 degrees of pitch and the ARKit node at
    25 degrees in the opposite direction. Both exceed the 20-degree target,
    making the planar IPPE mirror solution measurably worse than the true pose.
    """
    facing_camera_3x3: Float[ndarray, "3 3"] = np.diag(
        np.asarray([1.0, -1.0, -1.0], dtype=np.float64)
    )
    dual_cam_T_board: Mat4 = _transform(
        facing_camera_3x3 @ _rotx(np.deg2rad(28.0)) @ _roty(np.deg2rad(-8.0)),
        (-0.055, -0.015, 0.62),
    )
    arkit_cam_T_board: Mat4 = _transform(
        facing_camera_3x3 @ _rotx(np.deg2rad(-25.0)) @ _roty(np.deg2rad(10.0)),
        (0.065, 0.020, 0.60),
    )
    vioworld_T_cam: Mat4 = _transform(
        _roty(np.deg2rad(12.0)),
        (0.18, 0.04, -0.12),
    )
    return (
        SyntheticAlignmentGeometry(
            node_id="synthetic-dual",
            camera=CameraMode.DUAL,
            cam_T_board_rdf=dual_cam_T_board,
            world_T_rig=np.linalg.inv(RUB_T_RDF @ dual_cam_T_board),
            vioworld_T_cam=None,
            obliquity_deg=28.0,
        ),
        SyntheticAlignmentGeometry(
            node_id="synthetic-arkit",
            camera=CameraMode.ARKIT,
            cam_T_board_rdf=arkit_cam_T_board,
            world_T_rig=np.linalg.inv(RUB_T_RDF @ arkit_cam_T_board),
            vioworld_T_cam=vioworld_T_cam,
            obliquity_deg=25.0,
        ),
    )


async def run_synthetic_alignment(
    out_dir: Path = Path("/tmp/iphone-rerun-alignment-demo"),
    *,
    timeout_seconds: float = 60.0,
    fps: int = 12,
    frame_count: int = 12,
    min_solves: int = 4,
) -> SyntheticAlignmentResult:
    """Run two synthetic nodes through real loopback ingest until both freeze.

    Args:
        out_dir: Directory receiving ``synthetic-alignment.rrd`` and
            ``alignment.json``.
        timeout_seconds: Maximum time allowed for both nodes to freeze.
        fps: Video and ARKit-pose send cadence.
        frame_count: Number of independently encoded board frames per loop.
        min_solves: Stable accepted solves required for each freeze.

    Returns:
        Validated artifacts, ground truth, and measured recovery errors.

    Raises:
        TimeoutError: If either node fails to freeze before the deadline.
        ValueError: If a run parameter is non-positive.
    """
    if timeout_seconds <= 0.0 or fps <= 0 or frame_count <= 0 or min_solves <= 0:
        raise ValueError("timeout, fps, frame_count, and min_solves must be positive")
    output_root: Path = Path(out_dir)
    recording_root: Path = output_root / "recordings"
    output_root.mkdir(parents=True, exist_ok=True)
    intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
        camera_conventions="RDF",
        fl_x=720.0,
        fl_y=718.0,
        cx=320.0,
        cy=240.0,
        width=640,
        height=480,
    )
    geometries: tuple[SyntheticAlignmentGeometry, SyntheticAlignmentGeometry] = (
        alignment_geometries()
    )
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-synthetic-alignment")
    alignment: AlignmentCoordinator = AlignmentCoordinator(
        config=AlignmentConfig(
            min_solves=min_solves,
            window_size=min_solves,
            max_translation_spread_m=0.02,
            max_rotation_spread_deg=1.5,
            sample_hz=float(fps),
        ),
        artifact_root=recording_root,
        sink=logger,
    )
    server: CoordinatorServer

    def ensure_capture() -> None:
        """Adopt the auto-started capture before its first alignment event."""
        capture_id: str = server.health.capture.capture_id
        if capture_id and alignment.capture_id != capture_id:
            alignment.start_capture(capture_id)

    def on_video(event: VideoSampleEvent) -> None:
        """Feed one admitted video event to shared Rerun and alignment paths."""
        camera: CameraMode | str = server.camera_for(event.node_id)
        ensure_capture()
        logger.log_video(event, camera=camera)
        alignment.offer_video(event, camera)

    def on_pose(event: PoseSampleEvent) -> None:
        """Feed one admitted pose event to shared Rerun and alignment paths."""
        ensure_capture()
        logger.log_pose(event)
        if isinstance(event, ArkitPoseEvent):
            alignment.observe_pose(event)

    def on_calibration(event: CalibrationEvent) -> None:
        """Feed one admitted dual calibration to both downstream consumers."""
        ensure_capture()
        logger.on_calibration(event)
        alignment.observe_calibration(event)

    def on_imu(event: ImuSampleEvent) -> None:
        """Log one admitted IMU event from the complete synthetic node."""
        ensure_capture()
        logger.log_imu(event)

    def prepare_recording(camera_modes: Sequence[CameraMode | str]) -> bool:
        """Rotate the shared Rerun recording at the auto-start boundary."""
        logger.rotate_recording(camera_modes)
        return True

    server = CoordinatorServer(
        host="127.0.0.1",
        port=0,
        on_sample=on_video,
        on_pose=on_pose,
        on_imu=on_imu,
        on_calibration=on_calibration,
        on_capture_start=prepare_recording,
        auto_start=True,
        transfer_root=recording_root,
        clock_registry=logger.clock_registry,
        enable_depth=False,
    )
    nodes: list[SyntheticNode] = [
        _synthetic_node(
            geometry,
            intrinsics=intrinsics,
            fps=fps,
            frame_count=frame_count,
            port=0,
        )
        for geometry in geometries
    ]
    started_at: float = time.monotonic()
    await server.start()
    for node in nodes:
        node.port = server.port
    try:
        await asyncio.gather(*(node.start() for node in nodes))
        deadline: float = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            if all(
                (snapshot := alignment.snapshot(geometry.node_id, "wide")) is not None
                and snapshot.state == "frozen"
                for geometry in geometries
            ):
                break
            await asyncio.sleep(0.02)
        else:
            states: dict[str, str] = {
                geometry.node_id: (
                    "missing"
                    if (snapshot := alignment.snapshot(geometry.node_id, "wide")) is None
                    else snapshot.state
                )
                for geometry in geometries
            }
            raise TimeoutError(f"synthetic alignment did not freeze: {states}")
        elapsed_seconds: float = time.monotonic() - started_at
    finally:
        await asyncio.gather(*(node.close() for node in nodes), return_exceptions=True)
        await server.stop()
        alignment.wait_idle()
        persisted_path: Path | None = alignment.persist()
        rrd_bytes: bytes = logger.drain()
        rrd_path: Path = output_root / "synthetic-alignment.rrd"
        rrd_path.write_bytes(rrd_bytes)
        alignment.close()
    if persisted_path is None:
        raise RuntimeError("alignment coordinator did not persist an artifact")
    alignment_path: Path = output_root / "alignment.json"
    shutil.copyfile(persisted_path, alignment_path)
    artifact: AlignmentArtifact = load_alignment(alignment_path)
    ground_truth_by_node: dict[str, Mat4] = {
        geometry.node_id: geometry.world_T_rig.copy() for geometry in geometries
    }
    pose_errors_by_node: dict[str, PoseError] = {}
    for node in artifact.nodes:
        if node.world_T_rig_at_freeze is None:
            raise RuntimeError(f"node did not persist a frozen rig transform: {node.node_id}")
        recovered_world_T_rig: Mat4 = np.asarray(
            node.world_T_rig_at_freeze,
            dtype=np.float64,
        )
        expected_world_T_rig: Mat4 = ground_truth_by_node[node.node_id]
        pose_errors_by_node[node.node_id] = PoseError(
            translation_m=float(
                np.linalg.norm(
                    recovered_world_T_rig[:3, 3] - expected_world_T_rig[:3, 3]
                )
            ),
            rotation_deg=rotation_error_deg(
                recovered_world_T_rig[:3, :3],
                expected_world_T_rig[:3, :3],
            ),
        )
    expected_pairwise_distance_m: float = float(
        np.linalg.norm(
            geometries[0].world_T_rig[:3, 3] - geometries[1].world_T_rig[:3, 3]
        )
    )
    if len(artifact.pairwise_node_distances) != 1:
        raise RuntimeError("alignment artifact did not contain one frozen-node distance")
    return SyntheticAlignmentResult(
        rrd_path=rrd_path,
        alignment_path=alignment_path,
        artifact=artifact,
        ground_truth_by_node=ground_truth_by_node,
        pose_errors_by_node=pose_errors_by_node,
        expected_pairwise_distance_m=expected_pairwise_distance_m,
        recovered_pairwise_distance_m=artifact.pairwise_node_distances[0].translation_m,
        elapsed_seconds=elapsed_seconds,
    )


def _synthetic_node(
    geometry: SyntheticAlignmentGeometry,
    *,
    intrinsics: Intrinsics,
    fps: int,
    frame_count: int,
    port: int,
) -> SyntheticNode:
    """Build one full-protocol node streaming its rendered board view."""
    image_hw: UInt8[ndarray, "height width"] = render_board(
        AprilTagBoardSpec.makerworld_6x6().scaled(1.6),
        geometry.cam_T_board_rdf,
        intrinsics,
    )
    samples: list[SyntheticSample] = generate_h264_samples_from_frames(
        (image_hw for _ in range(frame_count)),
        fps=fps,
        keyframe_interval=1,
    )
    vioworld_T_cam: Mat4 | None = geometry.vioworld_T_cam
    pose_translation: tuple[float, float, float] | None = None
    pose_quaternion_xyzw: tuple[float, float, float, float] | None = None
    if vioworld_T_cam is not None:
        pose_translation = (
            float(vioworld_T_cam[0, 3]),
            float(vioworld_T_cam[1, 3]),
            float(vioworld_T_cam[2, 3]),
        )
        pose_quaternion_xyzw = _rotation_matrix_to_quaternion_xyzw(vioworld_T_cam[:3, :3])
    return SyntheticNode(
        port=port,
        loop_count=100,
        fps=fps,
        samples=samples,
        streams=(
            "video,pose,imu" if geometry.camera == CameraMode.ARKIT else "video,imu"
        ),
        node_id=geometry.node_id,
        camera=geometry.camera,
        intrinsics=intrinsics,
        pose_translation=pose_translation,
        pose_quaternion_xyzw=pose_quaternion_xyzw,
        video_start_delay_seconds=0.25,
    )


def _transform(
    rotation_3x3: Float[ndarray, "3 3"],
    translation_xyz: tuple[float, float, float],
) -> Mat4:
    """Build a float64 homogeneous transform."""
    transform_4x4: Mat4 = np.eye(4, dtype=np.float64)
    transform_4x4[:3, :3] = rotation_3x3
    transform_4x4[:3, 3] = translation_xyz
    return transform_4x4


def _rotx(angle_rad: float) -> Float[ndarray, "3 3"]:
    """Return a right-handed X-axis rotation."""
    cosine: float = float(np.cos(angle_rad))
    sine: float = float(np.sin(angle_rad))
    return np.asarray(
        [[1.0, 0.0, 0.0], [0.0, cosine, -sine], [0.0, sine, cosine]],
        dtype=np.float64,
    )


def _roty(angle_rad: float) -> Float[ndarray, "3 3"]:
    """Return a right-handed Y-axis rotation."""
    cosine: float = float(np.cos(angle_rad))
    sine: float = float(np.sin(angle_rad))
    return np.asarray(
        [[cosine, 0.0, sine], [0.0, 1.0, 0.0], [-sine, 0.0, cosine]],
        dtype=np.float64,
    )


def _rotation_matrix_to_quaternion_xyzw(
    rotation_3x3: Float[ndarray, "3 3"],
) -> tuple[float, float, float, float]:
    """Convert one proper rotation matrix to a normalized xyzw quaternion."""
    matrix_3x3: Float[ndarray, "3 3"] = np.asarray(rotation_3x3, dtype=np.float64)
    trace: float = float(np.trace(matrix_3x3))
    if trace > 0.0:
        scale: float = 2.0 * np.sqrt(trace + 1.0)
        quaternion_xyzw: np.ndarray = np.asarray(
            [
                (matrix_3x3[2, 1] - matrix_3x3[1, 2]) / scale,
                (matrix_3x3[0, 2] - matrix_3x3[2, 0]) / scale,
                (matrix_3x3[1, 0] - matrix_3x3[0, 1]) / scale,
                0.25 * scale,
            ],
            dtype=np.float64,
        )
    else:
        diagonal_index: int = int(np.argmax(np.diag(matrix_3x3)))
        next_index: int = (diagonal_index + 1) % 3
        final_index: int = (diagonal_index + 2) % 3
        scale = 2.0 * np.sqrt(
            1.0
            + matrix_3x3[diagonal_index, diagonal_index]
            - matrix_3x3[next_index, next_index]
            - matrix_3x3[final_index, final_index]
        )
        quaternion_xyzw = np.zeros(4, dtype=np.float64)
        quaternion_xyzw[diagonal_index] = 0.25 * scale
        quaternion_xyzw[next_index] = (
            matrix_3x3[next_index, diagonal_index]
            + matrix_3x3[diagonal_index, next_index]
        ) / scale
        quaternion_xyzw[final_index] = (
            matrix_3x3[final_index, diagonal_index]
            + matrix_3x3[diagonal_index, final_index]
        ) / scale
        quaternion_xyzw[3] = (
            matrix_3x3[final_index, next_index]
            - matrix_3x3[next_index, final_index]
        ) / scale
    quaternion_xyzw /= np.linalg.norm(quaternion_xyzw)
    return (
        float(quaternion_xyzw[0]),
        float(quaternion_xyzw[1]),
        float(quaternion_xyzw[2]),
        float(quaternion_xyzw[3]),
    )
