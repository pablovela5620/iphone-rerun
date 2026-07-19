"""Capture-scoped AprilTag alignment coordination and persistence."""

import concurrent.futures
from _thread import LockType, RLock as RLockType
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import Any, Final, Protocol, TypeAlias, runtime_checkable

import numpy as np
import serde
from numpy import ndarray
from serde.json import from_json
from simplecv.camera_parameters import Intrinsics, rescale_intri

from iphone_rerun.apriltag.detect import CameraDetections, DecoderRegistry, detect_tags
from iphone_rerun.apriltag.frames import DecodedVideoFrame, IncrementalH264Decoder, LatestFrameTap
from iphone_rerun.apriltag.solve import (
    BoardPoseSolve,
    PoseConvergence,
    PoseConvergenceSnapshot,
    resolve_tag_rotation,
    solve_board_pose,
    world_T_rig_from_camera,
    world_T_vioworld_from_arkit,
)
from iphone_rerun.atomic_json import write_json_atomic
from iphone_rerun.board import AprilTagBoardSpec, TagFamily, TagRotationDeg
from iphone_rerun.camera_geometry import quaternion_rotation_matrix
from iphone_rerun.samples import ArkitPoseEvent, CalibrationEvent, DepthSampleEvent, VideoSampleEvent
from iphone_rerun.streams import CameraMode

Mat4: TypeAlias = ndarray
ALIGNMENT_SCHEMA_VERSION: Final[str] = "iphone-rerun-alignment:v1"
DEPTH_PROBE_MAX_AGE_NS: Final[int] = 250_000_000
RUB_T_RDF: Final[Mat4] = np.diag(np.asarray([1.0, -1.0, -1.0, 1.0], dtype=np.float64))


@dataclass(frozen=True, slots=True)
class AlignmentConfig:
    """Operator configuration and convergence thresholds."""

    enabled: bool = True
    family: TagFamily = "tag36_h11"
    scale: float = 1.6
    tag_rotation_deg: TagRotationDeg | None = None
    min_solves: int = 10
    window_size: int = 14
    max_translation_spread_m: float = 0.02
    max_rotation_spread_deg: float = 1.5
    max_reproj_rmse_px: float = 3.0
    pose_pair_tolerance_ms: float = 50.0
    sample_hz: float = 2.0

    def __post_init__(self) -> None:
        if self.scale <= 0.0:
            raise ValueError("board scale must be positive")
        if self.pose_pair_tolerance_ms < 0.0:
            raise ValueError("pose pairing tolerance must be non-negative")
        if self.sample_hz <= 0.0:
            raise ValueError("sample_hz must be positive")


@dataclass(frozen=True, slots=True)
class AlignmentFreeze:
    """One immutable alignment result delivered to the logging surface."""

    node_id: str
    lens: str
    mode: CameraMode | str
    frozen_transform: Mat4
    world_T_rig_at_freeze: Mat4
    source_timestamp_ns: int
    paired_pose_timestamp_ns: int | None
    intrinsics: Intrinsics
    solve: BoardPoseSolve


@dataclass(frozen=True, slots=True)
class AlignmentFrameObservation:
    """One sampled frame and its board detections for operator QA logging."""

    frame: DecodedVideoFrame
    lens: str
    mode: CameraMode | str
    detections: CameraDetections


@dataclass(frozen=True, slots=True)
class AlignmentProjection:
    """One frozen solve whose projected board should be logged once."""

    frame: DecodedVideoFrame
    lens: str
    mode: CameraMode | str
    board: AprilTagBoardSpec
    intrinsics: Intrinsics
    solve: BoardPoseSolve


@runtime_checkable
class AlignmentSink(Protocol):
    """Logging callback required when a node alignment freezes."""

    def on_alignment_freeze(self, freeze: AlignmentFreeze) -> None:
        """Log or retain one newly frozen node transform."""


@serde.serde
@dataclass(frozen=True)
class BoardArtifact:
    """Physical board identity persisted with each capture."""

    family: str
    scale: float
    rows: int
    cols: int
    tag_size_m: float
    pitch_m: float
    plate_size_m: list[float]
    tag_rotation_deg: int | None
    board_hash: str


@serde.serde
@dataclass(frozen=True)
class IntrinsicsArtifact:
    """Exact pinhole used by the accepted solve."""

    fx: float
    fy: float
    cx: float
    cy: float
    width: int
    height: int
    camera_conventions: str


@serde.serde
@dataclass(frozen=True)
class ResidualArtifact:
    """Retained reprojection residual statistics."""

    count: int
    mean_px: float
    min_px: float
    max_px: float


@serde.serde
@dataclass(frozen=True)
class SpreadArtifact:
    """Maximum pairwise pose spread at the latest artifact write."""

    translation_m: float
    rotation_deg: float


@serde.serde
@dataclass(frozen=True)
class NodeAlignmentArtifact:
    """Alignment state and diagnostics for one stable node identity."""

    node_id: str
    lens: str
    mode: str
    state: str
    intrinsics: IntrinsicsArtifact | None
    n_solves: int
    accepted_count: int
    rejected_counts: dict[str, int]
    reprojection_rmse: ResidualArtifact
    pose_spread: SpreadArtifact
    frozen_transform: list[list[float]] | None
    world_T_rig_at_freeze: list[list[float]] | None
    first_solve_timestamp_ns: int | None
    frozen_timestamp_ns: int | None
    paired_pose_timestamp_ns: int | None


@serde.serde
@dataclass(frozen=True)
class PairwiseNodeDistance:
    """Distance between two aligned rig origins in the shared world."""

    node_a: str
    node_b: str
    translation_m: float


@serde.serde
@dataclass(frozen=True)
class AlignmentArtifact:
    """Versioned loadable alignment artifact for one capture."""

    schema_version: str
    capture_id: str
    board: BoardArtifact
    nodes: list[NodeAlignmentArtifact]
    pairwise_node_distances: list[PairwiseNodeDistance]


@dataclass(slots=True)
class _NodeAlignmentState:
    """Mutable bounded fusion and persistence metadata for one node."""

    node_id: str
    lens: str
    mode: CameraMode | str
    convergence: PoseConvergence
    intrinsics: Intrinsics | None = None
    first_solve_timestamp_ns: int | None = None
    frozen_timestamp_ns: int | None = None
    paired_pose_timestamp_ns: int | None = None
    last_solve: BoardPoseSolve | None = None
    world_T_rig_at_freeze: Mat4 | None = None
    freeze_emitted: bool = False
    projection_emitted: bool = False


@dataclass(slots=True)
class AlignmentCoordinator:
    """Fuse per-node board observations and freeze one transform per capture."""

    config: AlignmentConfig = field(default_factory=AlignmentConfig)
    artifact_root: Path = Path("coordinator-recordings")
    sink: AlignmentSink | None = None
    _capture_id: str | None = None
    _board: AprilTagBoardSpec = field(init=False)
    _poses_by_node: dict[str, deque[ArkitPoseEvent]] = field(default_factory=dict)
    _depth_by_node: dict[str, DepthSampleEvent] = field(default_factory=dict)
    _calibrations: dict[tuple[str, int, str], CalibrationEvent] = field(default_factory=dict)
    _states: dict[tuple[str, str], _NodeAlignmentState] = field(default_factory=dict)
    _executor: concurrent.futures.ThreadPoolExecutor = field(init=False)
    _taps: dict[tuple[str, str], LatestFrameTap] = field(default_factory=dict)
    _decoders: DecoderRegistry = field(default_factory=DecoderRegistry)
    _rotation_resolved: bool = field(init=False)
    _lock: RLockType = field(default_factory=RLockType)
    _persist_lock: LockType = field(default_factory=Lock)
    _rotation_lock: LockType = field(default_factory=Lock)
    _lifecycle_lock: LockType = field(default_factory=Lock)

    def __post_init__(self) -> None:
        self.artifact_root = Path(self.artifact_root)
        self._board = _configured_board(self.config)
        self._rotation_resolved = self.config.tag_rotation_deg is not None
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="iphone-rerun-alignment",
        )

    @property
    def board(self) -> AprilTagBoardSpec:
        """Return the currently resolved physical board."""
        with self._lock:
            return self._board

    @property
    def capture_id(self) -> str | None:
        """Return the active persisted capture identity."""
        with self._lock:
            return self._capture_id

    def start_capture(self, capture_id: str) -> None:
        """Reset bounded state and create the initial capture artifact."""
        with self._lifecycle_lock:
            with self._lock:
                if self._capture_id == capture_id:
                    return
                taps: tuple[LatestFrameTap, ...] = tuple(self._taps.values())
            for tap in taps:
                tap.wait_idle(timeout=2.0)
            with self._lock:
                self._capture_id = capture_id
                self._poses_by_node.clear()
                self._depth_by_node.clear()
                self._calibrations.clear()
                self._states.clear()
                self._taps.clear()
                self._decoders.clear()
                self._board = _configured_board(self.config)
                self._rotation_resolved = self.config.tag_rotation_deg is not None
                board: AprilTagBoardSpec = self._board
            self.persist()
            callback = getattr(self.sink, "on_alignment_board", None)
            if callback is not None and self.config.enabled:
                callback(board)

    def observe_pose(self, pose: ArkitPoseEvent) -> None:
        """Retain a bounded time-ordered ARKit pose history for pairing."""
        with self._lock:
            poses: deque[ArkitPoseEvent] = self._poses_by_node.setdefault(pose.node_id, deque(maxlen=240))
            poses.append(pose)

    def observe_depth(self, event: DepthSampleEvent) -> None:
        """Retain only the latest depth event reference for one node."""
        with self._lock:
            self._depth_by_node[event.node_id] = event

    def observe_calibration(self, calibration: CalibrationEvent) -> None:
        """Retain one exact epoch-and-stream camera calibration."""
        with self._lock:
            self._calibrations[(calibration.node_id, calibration.stream_epoch, calibration.stream_id)] = calibration

    def calibration(self, node_id: str, stream_epoch: int, stream_id: str) -> CalibrationEvent | None:
        """Return retained calibration for a decoded video frame."""
        with self._lock:
            return self._calibrations.get((node_id, stream_epoch, stream_id))

    def offer_video(self, sample: VideoSampleEvent, mode: CameraMode | str) -> None:
        """Offer video to a size-one worker tap without decoding on the caller."""
        if not self.config.enabled or mode not in (CameraMode.ARKIT, CameraMode.DUAL):
            return
        key: tuple[str, str] = (sample.node_id, sample.stream_id)
        with self._lock:
            tap: LatestFrameTap | None = self._taps.get(key)
            if tap is None:
                tap = LatestFrameTap(
                    decoder=IncrementalH264Decoder(),
                    executor=self._executor,
                    on_frame=lambda frame, capture_mode=mode: self._process_frame(frame, capture_mode),
                    sample_interval_seconds=1.0 / self.config.sample_hz,
                    on_error=lambda error, node_id=sample.node_id, lens=sample.stream_id.removeprefix(
                        "video/"
                    ), capture_mode=mode: self._on_tap_error(
                        error,
                        node_id=node_id,
                        lens=lens,
                        mode=capture_mode,
                    ),
                )
                self._taps[key] = tap
        tap.offer(sample)

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Wait for all currently offered decode work, primarily for shutdown/tests."""
        with self._lock:
            taps: tuple[LatestFrameTap, ...] = tuple(self._taps.values())
        return all(tap.wait_idle(timeout=timeout) for tap in taps)

    def close(self) -> None:
        """Persist final state, drain bounded work, and release worker threads."""
        self.wait_idle()
        self.persist()
        self._executor.shutdown(wait=True, cancel_futures=False)

    def reject(self, node_id: str, lens: str, mode: CameraMode | str, reason: str) -> PoseConvergenceSnapshot:
        """Record one stable rejection reason for a node before freeze."""
        with self._lock:
            for state in self._states.values():
                if state.node_id == node_id and state.convergence.frozen:
                    return state.convergence.snapshot()
            snapshot: PoseConvergenceSnapshot = self._state(node_id, lens, mode).convergence.reject(reason)
            return snapshot

    def accept_solve(
        self,
        *,
        node_id: str,
        lens: str,
        mode: CameraMode | str,
        solve: BoardPoseSolve,
        intrinsics: Intrinsics,
        source_timestamp_ns: int,
        cam_T_rig: Mat4 | None = None,
    ) -> PoseConvergenceSnapshot:
        """Convert a camera solve into a world anchor candidate and fuse it."""
        freeze: AlignmentFreeze | None = None
        with self._lock:
            frozen_state: _NodeAlignmentState | None = next(
                (
                    candidate
                    for candidate in self._states.values()
                    if candidate.node_id == node_id and candidate.convergence.frozen
                ),
                None,
            )
            if frozen_state is not None:
                return frozen_state.convergence.snapshot()
            state: _NodeAlignmentState = self._state(node_id, lens, mode)
            paired_pose_timestamp_ns: int | None = None
            # solve_board_pose uses OpenCV RDF, while ARKit and rig transforms are RUB.
            rub_T_board: Mat4 = RUB_T_RDF @ np.asarray(solve.cam_T_board, dtype=np.float64)
            if mode == CameraMode.ARKIT:
                pose: ArkitPoseEvent | None = self._nearest_pose(node_id, source_timestamp_ns)
                tolerance_ns: int = round(self.config.pose_pair_tolerance_ms * 1_000_000.0)
                if pose is None or abs(pose.source_timestamp_ns - source_timestamp_ns) > tolerance_ns:
                    snapshot = state.convergence.reject("pose_pair_timeout")
                    return snapshot
                paired_pose_timestamp_ns = pose.source_timestamp_ns
                vioworld_T_cam: Mat4 = _pose_matrix(pose)
                candidate: Mat4 = world_T_vioworld_from_arkit(rub_T_board, vioworld_T_cam)
            else:
                if cam_T_rig is None:
                    cam_T_rig = np.eye(4, dtype=np.float64)
                candidate = world_T_rig_from_camera(rub_T_board, np.asarray(cam_T_rig, dtype=np.float64))
            state.intrinsics = intrinsics
            state.last_solve = solve
            if state.first_solve_timestamp_ns is None:
                state.first_solve_timestamp_ns = source_timestamp_ns
            snapshot = state.convergence.add(
                candidate,
                n_tags=solve.n_tags,
                reproj_rmse_px=solve.reproj_rmse_px,
            )
            if snapshot.state == "frozen" and not state.freeze_emitted:
                assert snapshot.pose is not None
                world_T_rig_at_freeze: Mat4 = (
                    snapshot.pose @ vioworld_T_cam
                    if mode == CameraMode.ARKIT
                    else snapshot.pose.copy()
                )
                state.freeze_emitted = True
                state.frozen_timestamp_ns = source_timestamp_ns
                state.paired_pose_timestamp_ns = paired_pose_timestamp_ns
                state.world_T_rig_at_freeze = world_T_rig_at_freeze.copy()
                freeze = AlignmentFreeze(
                    node_id=node_id,
                    lens=lens,
                    mode=mode,
                    frozen_transform=snapshot.pose.copy(),
                    world_T_rig_at_freeze=world_T_rig_at_freeze,
                    source_timestamp_ns=source_timestamp_ns,
                    paired_pose_timestamp_ns=paired_pose_timestamp_ns,
                    intrinsics=intrinsics,
                    solve=solve,
                )
        if freeze is not None:
            self.persist()
        if freeze is not None and self.sink is not None:
            callback = getattr(self.sink, "on_alignment_freeze", None)
            if callback is not None:
                callback(freeze)
        return snapshot

    def snapshot(self, node_id: str, lens: str) -> PoseConvergenceSnapshot | None:
        """Return one detached alignment state when it exists."""
        with self._lock:
            state: _NodeAlignmentState | None = self._states.get((node_id, lens))
            return None if state is None else state.convergence.snapshot()

    def persist(self) -> Path | None:
        """Atomically rewrite the loadable capture artifact when active."""
        with self._persist_lock:
            with self._lock:
                if self._capture_id is None:
                    return None
                path: Path = self.artifact_root / self._capture_id / "alignment.json"
                artifact: AlignmentArtifact = self._artifact()
            write_json_atomic(path, artifact)
            return path

    def _process_frame(self, frame: DecodedVideoFrame, mode: CameraMode | str) -> None:
        """Detect and solve one sampled decoded frame on an alignment worker."""
        lens: str = frame.stream_id.removeprefix("video/")
        height: int
        width: int
        height, width = frame.gray_hw.shape
        with self._lock:
            board: AprilTagBoardSpec = self._board
            decoder: Any = self._decoders.get(
                f"{frame.node_id}:{lens}", board.family, width, height
            )
        detections: CameraDetections = detect_tags(
            frame.gray_hw,
            decoder,
            board,
            label=f"{frame.node_id}:{lens}",
        )
        callback = getattr(self.sink, "on_alignment_detections", None)
        if callback is not None:
            callback(AlignmentFrameObservation(frame=frame, lens=lens, mode=mode, detections=detections))
        with self._lock:
            if any(
                state.node_id == frame.node_id and state.convergence.frozen
                for state in self._states.values()
            ):
                return
        for reason, count in detections.rejected_counts.items():
            for _ in range(count):
                self.reject(frame.node_id, lens, mode, reason)
        if not detections.tag_ids:
            self.reject(frame.node_id, lens, mode, "no_board_tags")
            return
        intrinsics: Intrinsics | None = self._frame_intrinsics(frame, mode)
        if intrinsics is None:
            self.reject(frame.node_id, lens, mode, "intrinsics_missing")
            return
        with self._rotation_lock:
            with self._lock:
                rotation_resolved: bool = self._rotation_resolved
                board = self._board
            if not rotation_resolved:
                rotation: TagRotationDeg | None = resolve_tag_rotation(
                    detections,
                    board,
                    intrinsics,
                    max_reproj_rmse_px=self.config.max_reproj_rmse_px,
                )
                if rotation is None:
                    self.reject(frame.node_id, lens, mode, "rotation_unresolved")
                    return
                with self._lock:
                    self._board = replace(self._board, tag_rotation_deg=rotation)
                    self._rotation_resolved = True
                    board = self._board
        with self._lock:
            previous_solve: BoardPoseSolve | None = self._state(
                frame.node_id, lens, mode
            ).last_solve
            depth: DepthSampleEvent | None = self._depth_by_node.get(frame.node_id)
        depth_probe: Callable[[Mat4], float | None] | None = None
        if (
            mode == CameraMode.ARKIT
            and depth is not None
            and abs(depth.source_timestamp_ns - frame.source_timestamp_ns) <= DEPTH_PROBE_MAX_AGE_NS
        ):
            depth_probe = self._make_depth_probe(detections, board, frame, depth)
        solve: BoardPoseSolve | None = solve_board_pose(
            detections,
            board,
            intrinsics,
            max_reproj_rmse_px=self.config.max_reproj_rmse_px,
            prior_cam_T_board=None if previous_solve is None else previous_solve.cam_T_board,
            depth_probe=depth_probe,
        )
        if solve is None:
            self.reject(frame.node_id, lens, mode, "solve_or_reprojection_gate")
            return
        cam_T_rig: Mat4 | None = None
        if mode == CameraMode.DUAL:
            cam_T_rig = self._dual_cam_T_rig(frame)
            if cam_T_rig is None:
                self.reject(frame.node_id, lens, mode, "rig_extrinsics_missing")
                return
        snapshot: PoseConvergenceSnapshot = self.accept_solve(
            node_id=frame.node_id,
            lens=lens,
            mode=mode,
            solve=solve,
            intrinsics=intrinsics,
            source_timestamp_ns=frame.source_timestamp_ns,
            cam_T_rig=cam_T_rig,
        )
        emit_projection: bool = False
        with self._lock:
            state: _NodeAlignmentState = self._state(frame.node_id, lens, mode)
            if state.convergence.frozen and not state.projection_emitted:
                state.projection_emitted = True
                emit_projection = True
        if emit_projection:
            projection_callback = getattr(self.sink, "on_alignment_projection", None)
            if projection_callback is not None:
                projection_callback(
                    AlignmentProjection(
                        frame=frame,
                        lens=lens,
                        mode=mode,
                        board=board,
                        intrinsics=intrinsics,
                        solve=solve,
                    )
                )

    def _make_depth_probe(
        self,
        detections: CameraDetections,
        board: AprilTagBoardSpec,
        frame: DecodedVideoFrame,
        depth: DepthSampleEvent,
    ) -> Callable[[Mat4], float | None]:
        """Build a registered-depth residual scorer for detected board corners."""
        frame_height: int
        frame_width: int
        frame_height, frame_width = frame.gray_hw.shape
        depth_intrinsics_scale_xy: ndarray = np.asarray(
            [depth.width / frame_width, depth.height / frame_height], dtype=np.float64
        )
        depth_pixels_xy: ndarray = np.rint(
            detections.corners_px.reshape(-1, 2) * depth_intrinsics_scale_xy
        ).astype(np.int64)
        object_points_m: ndarray = np.vstack(
            [board.tag_corners_board(tag_id) for tag_id in detections.tag_ids]
        )

        def probe(candidate_cam_T_board: Mat4) -> float | None:
            depth_bytes_hw: ndarray = np.frombuffer(depth.data, dtype=np.uint8).reshape(
                depth.height, depth.row_stride_bytes
            )
            depth_hw: ndarray = depth_bytes_hw[:, : depth.width * 2].view("<u2")
            predicted_points_camera_m: ndarray = (
                np.asarray(candidate_cam_T_board[:3, :3], dtype=np.float64)
                @ object_points_m.T
                + np.asarray(candidate_cam_T_board[:3, 3], dtype=np.float64).reshape(3, 1)
            )
            residuals_m: list[float] = []
            for index, (depth_x, depth_y) in enumerate(depth_pixels_xy):
                if not (0 <= depth_x < depth.width and 0 <= depth_y < depth.height):
                    continue
                measured_value: int = int(depth_hw[depth_y, depth_x])
                if measured_value == 0 or measured_value == depth.invalid_value:
                    continue
                measured_m: float = measured_value * depth.unit_scale
                residuals_m.append(abs(float(predicted_points_camera_m[2, index]) - measured_m))
            if len(residuals_m) < 8:
                return None
            return float(np.median(np.asarray(residuals_m, dtype=np.float64)))

        return probe

    def _frame_intrinsics(self, frame: DecodedVideoFrame, mode: CameraMode | str) -> Intrinsics | None:
        """Return RDF intrinsics scaled to the decoded frame resolution."""
        if mode == CameraMode.ARKIT:
            with self._lock:
                pose: ArkitPoseEvent | None = self._nearest_pose(frame.node_id, frame.source_timestamp_ns)
            if pose is None:
                return None
            values: tuple[float, float, float, float] = pose.intrinsics_fx_fy_cx_cy
            resolution: tuple[int, int] = pose.resolution_wh
        else:
            calibration: CalibrationEvent | None = self.calibration(
                frame.node_id, frame.stream_epoch, frame.stream_id
            )
            if calibration is None:
                return None
            values = calibration.intrinsics_fx_fy_cx_cy
            resolution = calibration.resolution_wh
        intrinsics: Intrinsics = Intrinsics.from_focal_principal_point(
            camera_conventions="RDF",
            fl_x=values[0],
            fl_y=values[1],
            cx=values[2],
            cy=values[3],
            width=resolution[0],
            height=resolution[1],
        )
        height: int
        width: int
        height, width = frame.gray_hw.shape
        if (width, height) != resolution:
            intrinsics = rescale_intri(intrinsics, target_width=width, target_height=height)
        return intrinsics

    def _dual_cam_T_rig(self, frame: DecodedVideoFrame) -> Mat4 | None:
        """Map the wire parent-from-camera matrix to camera-from-rig."""
        calibration: CalibrationEvent | None = self.calibration(
            frame.node_id, frame.stream_epoch, frame.stream_id
        )
        if calibration is None:
            return None
        return cam_T_rig_from_calibration(calibration)

    def _on_tap_error(
        self,
        error: Exception,
        *,
        node_id: str,
        lens: str,
        mode: CameraMode | str,
    ) -> None:
        """Contain worker errors; frame-tap stats retain the count."""
        self.reject(node_id, lens, mode, "frame_processing_error")
        print(f"warning: alignment frame dropped: {error}", flush=True)

    def _state(self, node_id: str, lens: str, mode: CameraMode | str) -> _NodeAlignmentState:
        key: tuple[str, str] = (node_id, lens)
        state: _NodeAlignmentState | None = self._states.get(key)
        if state is None:
            state = _NodeAlignmentState(
                node_id=node_id,
                lens=lens,
                mode=mode,
                convergence=PoseConvergence(
                    min_solves=self.config.min_solves,
                    window_size=self.config.window_size,
                    max_translation_spread_m=self.config.max_translation_spread_m,
                    max_rotation_spread_deg=self.config.max_rotation_spread_deg,
                ),
            )
            self._states[key] = state
        return state

    def _nearest_pose(self, node_id: str, timestamp_ns: int) -> ArkitPoseEvent | None:
        poses: deque[ArkitPoseEvent] | None = self._poses_by_node.get(node_id)
        if not poses:
            return None
        return min(poses, key=lambda pose: abs(pose.source_timestamp_ns - timestamp_ns))

    def _artifact(self) -> AlignmentArtifact:
        board: AprilTagBoardSpec = self._board
        node_artifacts: list[NodeAlignmentArtifact] = []
        frozen_by_node: dict[str, Mat4] = {}
        for state in sorted(self._states.values(), key=lambda item: (item.node_id, item.lens)):
            snapshot: PoseConvergenceSnapshot = state.convergence.snapshot()
            if state.world_T_rig_at_freeze is not None:
                frozen_by_node[state.node_id] = state.world_T_rig_at_freeze
            node_artifacts.append(_node_artifact(state, snapshot))
        pairwise: list[PairwiseNodeDistance] = []
        node_ids: list[str] = sorted(frozen_by_node)
        for index, node_a in enumerate(node_ids):
            for node_b in node_ids[index + 1 :]:
                relative: Mat4 = np.linalg.inv(frozen_by_node[node_a]) @ frozen_by_node[node_b]
                pairwise.append(
                    PairwiseNodeDistance(
                        node_a=node_a,
                        node_b=node_b,
                        translation_m=float(np.linalg.norm(relative[:3, 3])),
                    )
                )
        return AlignmentArtifact(
            schema_version=ALIGNMENT_SCHEMA_VERSION,
            capture_id=self._capture_id or "",
            board=BoardArtifact(
                family=board.family,
                scale=self.config.scale,
                rows=board.rows,
                cols=board.cols,
                tag_size_m=board.tag_size_m,
                pitch_m=board.pitch_m,
                plate_size_m=list(board.plate_size_m),
                tag_rotation_deg=board.tag_rotation_deg,
                board_hash=board.board_hash(),
            ),
            nodes=node_artifacts,
            pairwise_node_distances=pairwise,
        )


def _pose_matrix(pose: ArkitPoseEvent) -> Mat4:
    """Return the ARKit VIO world-from-camera transform."""
    matrix: Mat4 = np.eye(4, dtype=np.float64)
    matrix[:3, :3] = quaternion_rotation_matrix(pose.quaternion_xyzw)
    matrix[:3, 3] = pose.translation
    return matrix


def _configured_board(config: AlignmentConfig) -> AprilTagBoardSpec:
    """Build the capture-initial board, leaving auto rotation unresolved at zero."""
    board: AprilTagBoardSpec = AprilTagBoardSpec.makerworld_6x6().scaled(config.scale)
    board = replace(board, family=config.family)
    if config.tag_rotation_deg is not None:
        board = replace(board, tag_rotation_deg=config.tag_rotation_deg)
    return board


def cam_T_rig_from_calibration(calibration: CalibrationEvent) -> Mat4 | None:
    """Return camera-from-rig from a column-major wire rig-from-camera matrix."""
    if not calibration.parent_stream_id:
        return np.eye(4, dtype=np.float64)
    if len(calibration.parent_from_camera) != 16:
        return None
    rig_T_cam: Mat4 = np.asarray(calibration.parent_from_camera, dtype=np.float64).reshape(
        (4, 4), order="F"
    )
    return np.linalg.inv(rig_T_cam)


def _intrinsics_artifact(intrinsics: Intrinsics | None) -> IntrinsicsArtifact | None:
    if intrinsics is None:
        return None
    assert intrinsics.fl_x is not None and intrinsics.fl_y is not None
    assert intrinsics.cx is not None and intrinsics.cy is not None
    return IntrinsicsArtifact(
        fx=float(intrinsics.fl_x),
        fy=float(intrinsics.fl_y),
        cx=float(intrinsics.cx),
        cy=float(intrinsics.cy),
        width=intrinsics.width,
        height=intrinsics.height,
        camera_conventions=str(intrinsics.camera_conventions),
    )


def _node_artifact(state: _NodeAlignmentState, snapshot: PoseConvergenceSnapshot) -> NodeAlignmentArtifact:
    return NodeAlignmentArtifact(
        node_id=state.node_id,
        lens=state.lens,
        mode=str(state.mode),
        state=snapshot.state,
        intrinsics=_intrinsics_artifact(state.intrinsics),
        n_solves=snapshot.accepted_count,
        accepted_count=snapshot.accepted_count,
        rejected_counts=snapshot.rejected_counts,
        reprojection_rmse=ResidualArtifact(
            count=snapshot.residuals.count,
            mean_px=snapshot.residuals.mean_px,
            min_px=snapshot.residuals.min_px,
            max_px=snapshot.residuals.max_px,
        ),
        pose_spread=SpreadArtifact(
            translation_m=snapshot.spread.translation_m,
            rotation_deg=snapshot.spread.rotation_deg,
        ),
        frozen_transform=None if snapshot.state != "frozen" or snapshot.pose is None else snapshot.pose.tolist(),
        world_T_rig_at_freeze=(
            None if state.world_T_rig_at_freeze is None else state.world_T_rig_at_freeze.tolist()
        ),
        first_solve_timestamp_ns=state.first_solve_timestamp_ns,
        frozen_timestamp_ns=state.frozen_timestamp_ns,
        paired_pose_timestamp_ns=state.paired_pose_timestamp_ns,
    )


def load_alignment(path: Path) -> AlignmentArtifact:
    """Load and validate one versioned alignment artifact."""
    artifact: AlignmentArtifact = from_json(AlignmentArtifact, Path(path).read_text(encoding="utf-8"))
    if artifact.schema_version != ALIGNMENT_SCHEMA_VERSION:
        raise ValueError(f"unsupported alignment schema: {artifact.schema_version}")
    return artifact
