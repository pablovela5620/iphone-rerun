"""Capture-scoped AprilTag alignment coordination and persistence."""

import concurrent.futures
from _thread import LockType, RLock as RLockType
from collections import OrderedDict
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
from iphone_rerun.camera_geometry import RunIdentity, quaternion_rotation_matrix
from iphone_rerun.samples import ArkitPoseEvent, CalibrationEvent, VideoSampleEvent
from iphone_rerun.streams import CameraMode

Mat4: TypeAlias = ndarray
ALIGNMENT_SCHEMA_VERSION: Final[str] = "iphone-rerun-alignment:v1"
FLAT_VIEW_HINT_REJECTIONS: Final[int] = 30
"""Solve-gate rejection count that triggers the one-time repositioning hint."""
SOLVE_GATE_REASON: Final[str] = "solve_or_reprojection_gate"
"""Rejection reason shared by the solve gate and the flat-view hint check."""
RUB_T_RDF: Final[Mat4] = np.diag(np.asarray([1.0, -1.0, -1.0, 1.0], dtype=np.float64))
POSE_HISTORY_CAPACITY: Final[int] = 512
"""Maximum exact capture poses retained across active nodes."""
PoseCaptureKey: TypeAlias = tuple[str, str, int, int, int]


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
    """Logging callbacks the alignment coordinator drives on its sink."""

    def on_alignment_board(self, board: AprilTagBoardSpec) -> None:
        """Log the static board geometry for a new capture."""

    def on_alignment_detections(self, observation: "AlignmentFrameObservation") -> None:
        """Log one sampled frame's 2D tag detections."""

    def on_alignment_freeze(self, freeze: AlignmentFreeze) -> None:
        """Log or retain one newly frozen node transform."""

    def on_alignment_projection(self, projection: "AlignmentProjection") -> None:
        """Log one frozen solve's projected-board QA overlay."""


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
    _generation: int = 0
    _board: AprilTagBoardSpec = field(init=False)
    _poses_by_capture: OrderedDict[PoseCaptureKey, ArkitPoseEvent] = field(default_factory=OrderedDict)
    _calibrations: dict[tuple[str, RunIdentity, str], CalibrationEvent] = field(default_factory=dict)
    _states: dict[tuple[str, str], _NodeAlignmentState] = field(default_factory=dict)
    _executor: concurrent.futures.ThreadPoolExecutor = field(init=False)
    _taps: dict[tuple[str, RunIdentity, str], LatestFrameTap] = field(default_factory=dict)
    _run_by_node: dict[str, RunIdentity] = field(default_factory=dict)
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

    @property
    def generation(self) -> int:
        """Return the monotonic capture generation fencing offered frame jobs."""
        with self._lock:
            return self._generation

    def start_capture(self, capture_id: str) -> None:
        """Reset bounded state and create the initial capture artifact."""
        with self._lifecycle_lock:
            with self._lock:
                if self._capture_id == capture_id:
                    return
                self._generation += 1
                taps: tuple[LatestFrameTap, ...] = tuple(self._taps.values())
            for tap in taps:
                tap.retire()
                tap.wait_idle(timeout=2.0)
            with self._lock:
                self._capture_id = capture_id
                self._poses_by_capture.clear()
                self._calibrations.clear()
                self._states.clear()
                self._taps.clear()
                self._run_by_node.clear()
                self._decoders.clear()
                self._board = _configured_board(self.config)
                self._rotation_resolved = self.config.tag_rotation_deg is not None
                board: AprilTagBoardSpec = self._board
            self.persist()
            if self.sink is not None and self.config.enabled:
                self.sink.on_alignment_board(board)

    def retire_generation(self) -> None:
        """Fence all currently offered frame jobs without installing new state."""
        with self._lifecycle_lock:
            with self._lock:
                self._generation += 1
                taps: tuple[LatestFrameTap, ...] = tuple(self._taps.values())
                self._taps.clear()
                self._decoders.clear()
            for tap in taps:
                tap.retire()

    def observe_pose(self, pose: ArkitPoseEvent) -> None:
        """Retain a bounded exact-capture ARKit pose map for frame pairing."""
        with self._lock:
            self._adopt_run(pose.node_id, _run_identity(pose))
            key: PoseCaptureKey = _pose_capture_key(
                pose.node_id,
                pose.session_id,
                pose.control_generation,
                pose.stream_epoch,
                pose.capture_id,
            )
            self._poses_by_capture[key] = pose
            self._poses_by_capture.move_to_end(key)
            while len(self._poses_by_capture) > POSE_HISTORY_CAPACITY:
                self._poses_by_capture.popitem(last=False)

    def observe_calibration(self, calibration: CalibrationEvent) -> None:
        """Retain one exact epoch-and-stream camera calibration."""
        with self._lock:
            run: RunIdentity = _run_identity(calibration)
            self._adopt_run(calibration.node_id, run)
            self._calibrations[(calibration.node_id, run, calibration.stream_id)] = calibration

    def calibration(
        self,
        node_id: str,
        session_id: str,
        control_generation: int,
        stream_epoch: int,
        stream_id: str,
    ) -> CalibrationEvent | None:
        """Return retained calibration for a decoded video frame."""
        with self._lock:
            run: RunIdentity = RunIdentity(session_id, control_generation, stream_epoch)
            return self._calibrations.get((node_id, run, stream_id))

    def offer_video(self, sample: VideoSampleEvent, mode: CameraMode | str) -> None:
        """Offer video to a size-one worker tap without decoding on the caller."""
        if not self.config.enabled or mode not in (CameraMode.ARKIT, CameraMode.DUAL):
            return
        run: RunIdentity = _run_identity(sample)
        key: tuple[str, RunIdentity, str] = (sample.node_id, run, sample.stream_id)
        with self._lock:
            self._adopt_run(sample.node_id, run)
            if any(
                state.node_id == sample.node_id and state.convergence.frozen
                for state in self._states.values()
            ):
                return
            tap: LatestFrameTap | None = self._taps.get(key)
            if tap is None:
                generation: int = self._generation
                tap = LatestFrameTap(
                    decoder=IncrementalH264Decoder(),
                    executor=self._executor,
                    on_frame=lambda frame, capture_mode=mode, job_generation=generation: self._process_frame(
                        frame,
                        capture_mode,
                        job_generation,
                    ),
                    sample_interval_seconds=1.0 / self.config.sample_hz,
                    on_error=lambda error, node_id=sample.node_id, lens=sample.stream_id.removeprefix(
                        "video/"
                    ), capture_mode=mode, job_generation=generation: self._on_tap_error(
                        error,
                        node_id=node_id,
                        lens=lens,
                        mode=capture_mode,
                        generation=job_generation,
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

    def _maybe_hint_flat_view(
        self, node_id: str, lens: str, snapshot: PoseConvergenceSnapshot
    ) -> None:
        """Print one repositioning hint when solves keep failing without progress.

        A stream of gate rejections with few accepted solves means the board is
        viewed too flat (mirror-ambiguous) or too poorly to trust; no amount of
        waiting fixes physics, only the operator can.
        """
        rejections: int = snapshot.rejected_counts.get(SOLVE_GATE_REASON, 0)
        if rejections != FLAT_VIEW_HINT_REJECTIONS or snapshot.accepted_count >= self.config.min_solves:
            return
        print(
            f"alignment: {node_id} {lens} keeps seeing the board too flat to solve"
            " a trustworthy pose — angle the phone (or board) ~15 degrees.",
            flush=True,
        )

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
        session_id: str = "",
        control_generation: int = 0,
        stream_epoch: int = 0,
        capture_id: int = 0,
        source_timestamp_ns: int,
        cam_T_rig: Mat4 | None = None,
        generation: int | None = None,
    ) -> PoseConvergenceSnapshot:
        """Convert a camera solve into a world anchor candidate and fuse it."""
        freeze: AlignmentFreeze | None = None
        with self._lock:
            run: RunIdentity = RunIdentity(session_id, control_generation, stream_epoch)
            if generation is not None and generation != self._generation:
                return self._new_convergence().reject("stale_generation")
            if mode == CameraMode.ARKIT and self._run_by_node.get(node_id) != run:
                return self._new_convergence().reject("stale_run")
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
                pose: ArkitPoseEvent | None = self._exact_pose(
                    node_id,
                    session_id,
                    control_generation,
                    stream_epoch,
                    capture_id,
                )
                if pose is None:
                    snapshot = state.convergence.reject("pose_pair_missing")
                    return snapshot
                paired_pose_timestamp_ns = pose.source_timestamp_ns
                vioworld_T_cam: Mat4 = _pose_matrix(pose)
                candidate: Mat4 = world_T_vioworld_from_arkit(rub_T_board, vioworld_T_cam)
            else:
                if cam_T_rig is None:
                    cam_T_rig = np.eye(4, dtype=np.float64)
                candidate = world_T_rig_from_camera(rub_T_board, np.asarray(cam_T_rig, dtype=np.float64))
            state.intrinsics = intrinsics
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
                self._retire_node_taps(node_id, run)
        if freeze is not None:
            self._persist_generation(generation)
        if freeze is not None and self.sink is not None:
            with self._lock:
                if generation is None or generation == self._generation:
                    if mode != CameraMode.ARKIT or self._run_by_node.get(node_id) == run:
                        self.sink.on_alignment_freeze(freeze)
        return snapshot

    def snapshot(self, node_id: str, lens: str) -> PoseConvergenceSnapshot | None:
        """Return one detached alignment state when it exists."""
        with self._lock:
            state: _NodeAlignmentState | None = self._states.get((node_id, lens))
            return None if state is None else state.convergence.snapshot()

    def persist(self) -> Path | None:
        """Atomically rewrite the loadable capture artifact when active."""
        return self._persist_generation(None)

    def _persist_generation(self, generation: int | None) -> Path | None:
        """Persist only if the supplied worker generation is still current."""
        with self._persist_lock:
            with self._lock:
                if generation is not None and generation != self._generation:
                    return None
                if self._capture_id is None:
                    return None
                path: Path = self.artifact_root / self._capture_id / "alignment.json"
                artifact: AlignmentArtifact = self._artifact()
            write_json_atomic(path, artifact)
            return path

    def _process_frame(
        self,
        frame: DecodedVideoFrame,
        mode: CameraMode | str,
        generation: int,
    ) -> None:
        """Detect and solve one sampled decoded frame on an alignment worker."""
        lens: str = frame.stream_id.removeprefix("video/")
        height: int
        width: int
        height, width = frame.gray_hw.shape
        with self._lock:
            run: RunIdentity = _run_identity(frame)
            if not self._job_is_current(frame, generation):
                return
            board: AprilTagBoardSpec = self._board
            decoder: Any = self._decoders.get(
                f"{frame.node_id}:{run.session_id}:{run.control_generation}:{run.stream_epoch}:{lens}",
                board.family,
                width,
                height,
            )
        detections: CameraDetections = detect_tags(
            frame.gray_hw,
            decoder,
            board,
            label=f"{frame.node_id}:{lens}",
        )
        with self._lock:
            if not self._job_is_current(frame, generation):
                return
            if self.sink is not None:
                self.sink.on_alignment_detections(
                    AlignmentFrameObservation(frame=frame, lens=lens, mode=mode, detections=detections)
                )
            if any(
                state.node_id == frame.node_id and state.convergence.frozen
                for state in self._states.values()
            ):
                return
        for reason, count in detections.rejected_counts.items():
            for _ in range(count):
                self._reject_frame(frame, lens, mode, reason, generation)
        if not detections.tag_ids:
            self._reject_frame(frame, lens, mode, "no_board_tags", generation)
            return
        intrinsics: Intrinsics | None = self._frame_intrinsics(frame, mode)
        if intrinsics is None:
            self._reject_frame(frame, lens, mode, "intrinsics_missing", generation)
            return
        with self._rotation_lock:
            with self._lock:
                if not self._job_is_current(frame, generation):
                    return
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
                    self._reject_frame(frame, lens, mode, "rotation_unresolved", generation)
                    return
                with self._lock:
                    if not self._job_is_current(frame, generation):
                        return
                    self._board = replace(self._board, tag_rotation_deg=rotation)
                    self._rotation_resolved = True
                    board = self._board
        solve: BoardPoseSolve | None = solve_board_pose(
            detections,
            board,
            intrinsics,
            max_reproj_rmse_px=self.config.max_reproj_rmse_px,
        )
        if solve is None:
            snapshot = self._reject_frame(frame, lens, mode, SOLVE_GATE_REASON, generation)
            self._maybe_hint_flat_view(frame.node_id, lens, snapshot)
            return
        cam_T_rig: Mat4 | None = None
        if mode == CameraMode.DUAL:
            cam_T_rig = self._dual_cam_T_rig(frame)
            if cam_T_rig is None:
                self._reject_frame(frame, lens, mode, "rig_extrinsics_missing", generation)
                return
        snapshot: PoseConvergenceSnapshot = self.accept_solve(
            node_id=frame.node_id,
            lens=lens,
            mode=mode,
            solve=solve,
            intrinsics=intrinsics,
            session_id=frame.session_id,
            control_generation=frame.control_generation,
            stream_epoch=frame.stream_epoch,
            capture_id=frame.capture_id,
            source_timestamp_ns=frame.source_timestamp_ns,
            cam_T_rig=cam_T_rig,
            generation=generation,
        )
        emit_projection: bool = False
        with self._lock:
            if not self._job_is_current(frame, generation):
                return
            state: _NodeAlignmentState = self._state(frame.node_id, lens, mode)
            if state.convergence.frozen and not state.projection_emitted:
                state.projection_emitted = True
                emit_projection = True
            if emit_projection and self.sink is not None:
                self.sink.on_alignment_projection(
                    AlignmentProjection(
                        frame=frame,
                        lens=lens,
                        mode=mode,
                        board=board,
                        intrinsics=intrinsics,
                        solve=solve,
                    )
                )

    def _frame_intrinsics(self, frame: DecodedVideoFrame, mode: CameraMode | str) -> Intrinsics | None:
        """Return RDF intrinsics scaled to the decoded frame resolution."""
        if mode == CameraMode.ARKIT:
            with self._lock:
                pose: ArkitPoseEvent | None = self._exact_pose(
                    frame.node_id,
                    frame.session_id,
                    frame.control_generation,
                    frame.stream_epoch,
                    frame.capture_id,
                )
            if pose is None:
                return None
            values: tuple[float, float, float, float] = pose.intrinsics_fx_fy_cx_cy
            resolution: tuple[int, int] = pose.resolution_wh
        else:
            calibration: CalibrationEvent | None = self.calibration(
                frame.node_id,
                frame.session_id,
                frame.control_generation,
                frame.stream_epoch,
                frame.stream_id,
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
            frame.node_id,
            frame.session_id,
            frame.control_generation,
            frame.stream_epoch,
            frame.stream_id,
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
        generation: int,
    ) -> None:
        """Contain worker errors; frame-tap stats retain the count."""
        with self._lock:
            if generation != self._generation:
                return
        self.reject(node_id, lens, mode, "frame_processing_error")
        print(f"warning: alignment frame dropped: {error}", flush=True)

    def _reject_frame(
        self,
        frame: DecodedVideoFrame,
        lens: str,
        mode: CameraMode | str,
        reason: str,
        generation: int,
    ) -> PoseConvergenceSnapshot:
        """Reject a frame only while its capture and run fences remain current."""
        with self._lock:
            if not self._job_is_current(frame, generation):
                return self._new_convergence().reject("stale_generation")
            return self.reject(frame.node_id, lens, mode, reason)

    def _job_is_current(self, frame: DecodedVideoFrame, generation: int) -> bool:
        """Return whether a frame job still owns both capture and node run state."""
        return (
            generation == self._generation
            and self._run_by_node.get(frame.node_id) == _run_identity(frame)
        )

    def _state(self, node_id: str, lens: str, mode: CameraMode | str) -> _NodeAlignmentState:
        key: tuple[str, str] = (node_id, lens)
        state: _NodeAlignmentState | None = self._states.get(key)
        if state is None:
            state = _NodeAlignmentState(
                node_id=node_id,
                lens=lens,
                mode=mode,
                convergence=self._new_convergence(),
            )
            self._states[key] = state
        return state

    def _new_convergence(self) -> PoseConvergence:
        """Build one convergence state with the configured gates."""
        return PoseConvergence(
            min_solves=self.config.min_solves,
            window_size=self.config.window_size,
            max_translation_spread_m=self.config.max_translation_spread_m,
            max_rotation_spread_deg=self.config.max_rotation_spread_deg,
        )

    def _adopt_run(self, node_id: str, run: RunIdentity) -> None:
        """Install one node run and discard every superseded run-owned value."""
        previous: RunIdentity | None = self._run_by_node.get(node_id)
        if previous is None:
            self._run_by_node[node_id] = run
            return
        if previous == run:
            return
        self._run_by_node[node_id] = run
        self._poses_by_capture = OrderedDict(
            (key, pose) for key, pose in self._poses_by_capture.items() if key[0] != node_id
        )
        self._calibrations = {
            key: calibration for key, calibration in self._calibrations.items() if key[0] != node_id
        }
        self._states = {
            key: state for key, state in self._states.items() if state.node_id != node_id
        }
        retired_taps: tuple[LatestFrameTap, ...] = tuple(
            tap for key, tap in self._taps.items() if key[0] == node_id
        )
        self._taps = {key: tap for key, tap in self._taps.items() if key[0] != node_id}
        for tap in retired_taps:
            tap.retire()
        self._decoders.clear()

    def _retire_node_taps(self, node_id: str, run: RunIdentity) -> None:
        """Retire every compressed-frame tap after one node freezes."""
        keys: tuple[tuple[str, RunIdentity, str], ...] = tuple(
            key for key in self._taps if key[0] == node_id and key[1] == run
        )
        for key in keys:
            tap: LatestFrameTap = self._taps.pop(key)
            tap.retire()

    def _exact_pose(
        self,
        node_id: str,
        session_id: str,
        control_generation: int,
        stream_epoch: int,
        capture_id: int,
    ) -> ArkitPoseEvent | None:
        """Return only the pose captured with the supplied frame identity."""
        key: PoseCaptureKey = _pose_capture_key(
            node_id,
            session_id,
            control_generation,
            stream_epoch,
            capture_id,
        )
        return self._poses_by_capture.get(key)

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
                tag_rotation_deg=(board.tag_rotation_deg if self._rotation_resolved else None),
                board_hash=board.board_hash(rotation_resolved=self._rotation_resolved),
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


def _pose_capture_key(
    node_id: str,
    session_id: str,
    control_generation: int,
    stream_epoch: int,
    capture_id: int,
) -> PoseCaptureKey:
    """Build the full run-and-capture identity used for exact pose pairing."""
    return (node_id, session_id, control_generation, stream_epoch, capture_id)


def _run_identity(
    value: ArkitPoseEvent | CalibrationEvent | VideoSampleEvent | DecodedVideoFrame,
) -> RunIdentity:
    """Return the session/Control/epoch identity shared by run-owned values."""
    return RunIdentity(value.session_id, value.control_generation, value.stream_epoch)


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
