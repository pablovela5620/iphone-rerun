"""Dual-camera rig calibration, motion, depth geometry, and replay logging."""

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import rerun as rr

from iphone_rerun.camera_geometry import (
    NodeMode,
    Pinhole,
    StreamKey,
    ensure_lowres_pinhole,
    motion_rig_quaternion,
    pinhole_archetype,
)
from iphone_rerun.samples import CalibrationEvent, DepthSampleEvent, MotionAttitudeEvent, VideoSampleEvent
from iphone_rerun.streams import (
    DEPTH_LIDAR,
    dual_camera_entity,
    dual_pinhole_entity,
    dual_pinhole_lowres_entity,
    dual_rig_entity,
)


@dataclass(frozen=True, slots=True)
class MotionReplaySnapshot:
    """Latest orientation-only dual-rig state for one node and epoch."""

    epoch: int
    """Capture epoch owning the attitude."""
    time_seconds: float
    """Latest logged node time at which the attitude must be replayed."""
    quaternion_xyzw: tuple[float, float, float, float]
    """Latest mapped world-from-rig rotation in xyzw order."""


@dataclass(frozen=True, slots=True)
class DepthMapSnapshot:
    """Payload-free metadata retained from the latest dual depth map."""

    width: int
    """Delivered depth-map width."""
    height: int
    """Delivered depth-map height."""
    source_timestamp_ns: int
    """Source time used for calibration backfill."""
    session_id: str
    """Capture session owning the map."""
    stream_epoch: int
    """Stream epoch owning the map."""

    def matches_run(self, session_id: str, stream_epoch: int) -> bool:
        """Return whether calibration and depth metadata share a run."""
        return self.session_id == session_id and self.stream_epoch == stream_epoch


@dataclass(slots=True)
class DualRigLogger:
    """Own all per-recording dual-rig state.

    The facade invokes every method while holding its single recording lock.
    """

    recording: Any
    """Recording receiving dual-rig archetypes."""
    calibrations_by_stream: dict[StreamKey, CalibrationEvent] = field(default_factory=dict)
    """Epoch-scoped camera calibration for late-joining viewers."""
    _logged_calibrations_by_stream: dict[StreamKey, CalibrationEvent] = field(default_factory=dict)
    """Last temporal calibration emitted per exact stream."""
    motion_replay_by_node: dict[str, MotionReplaySnapshot] = field(default_factory=dict)
    """Latest attitude replay per node."""
    _motion_coordinates_logged: bool = False
    """Whether global dual-rig Y-up coordinates were logged."""
    lowres_pinhole_by_node: dict[str, Pinhole] = field(default_factory=dict)
    """Latest calibrated LiDAR pinhole per node."""
    last_depth_by_node: dict[str, DepthMapSnapshot] = field(default_factory=dict)
    """Latest payload-free LiDAR map metadata per node."""

    def reset(self, recording: Any) -> None:
        """Reset recording-scoped state and switch the recording sink."""
        self.recording = recording
        self.calibrations_by_stream.clear()
        self._logged_calibrations_by_stream.clear()
        self.motion_replay_by_node.clear()
        self._motion_coordinates_logged = False
        self.lowres_pinhole_by_node.clear()
        self.last_depth_by_node.clear()

    def clear_motion_replay(self, node_id: str) -> None:
        """Discard attitude replay invalidated by a mode or run transition."""
        self.motion_replay_by_node.pop(node_id, None)

    def log_motion_pose(self, sample: MotionAttitudeEvent, time_seconds: float) -> None:
        """Log one mapped dual-rig rotation without a translation measurement."""
        if not self._motion_coordinates_logged:
            self.recording.log("video", rr.ViewCoordinates.RIGHT_HAND_Y_UP, static=True)
            self._motion_coordinates_logged = True
        rig_quaternion_xyzw: tuple[float, float, float, float] = motion_rig_quaternion(sample.quaternion_xyzw)
        self.recording.log(
            dual_rig_entity(sample.node_id),
            rr.Transform3D(quaternion=rr.Quaternion(xyzw=list(rig_quaternion_xyzw))),
        )
        self.motion_replay_by_node[sample.node_id] = MotionReplaySnapshot(
            epoch=sample.stream_epoch, time_seconds=time_seconds, quaternion_xyzw=rig_quaternion_xyzw
        )

    def cache_calibration(self, calibration: CalibrationEvent) -> DepthMapSnapshot | None:
        """Cache calibration and return matching depth metadata for backfill."""
        key: StreamKey = StreamKey(
            calibration.node_id, calibration.session_id, calibration.stream_epoch, calibration.stream_id
        )
        self.calibrations_by_stream[key] = calibration
        if calibration.stream_id != DEPTH_LIDAR:
            return None
        depth: DepthMapSnapshot | None = self.last_depth_by_node.get(calibration.node_id)
        if depth is not None and depth.matches_run(calibration.session_id, calibration.stream_epoch):
            return depth
        return None

    def log_calibration_if_active(self, calibration: CalibrationEvent, mode_by_node: dict[str, NodeMode]) -> None:
        """Log a cached video calibration when its node run is active."""
        if calibration.stream_id == DEPTH_LIDAR:
            return
        key: StreamKey = StreamKey(
            calibration.node_id, calibration.session_id, calibration.stream_epoch, calibration.stream_id
        )
        mode: NodeMode | None = mode_by_node.get(calibration.node_id)
        if mode is not None and mode.matches_run(calibration.session_id, calibration.stream_epoch):
            if self._logged_calibrations_by_stream.get(key) != calibration:
                self._log_stream_calibration(calibration)
                self._logged_calibrations_by_stream[key] = calibration

    def log_video_calibration(self, sample: VideoSampleEvent) -> None:
        """Emit calibration immediately before its first matching video sample."""
        key: StreamKey = StreamKey(sample.node_id, sample.session_id, sample.stream_epoch, sample.stream_id)
        calibration: CalibrationEvent | None = self.calibrations_by_stream.get(key)
        if calibration is not None and self._logged_calibrations_by_stream.get(key) != calibration:
            self._log_stream_calibration(calibration)
            self._logged_calibrations_by_stream[key] = calibration

    def remember_depth(self, sample: DepthSampleEvent) -> DepthMapSnapshot:
        """Retain only dual-depth metadata needed for calibration backfill."""
        depth: DepthMapSnapshot = DepthMapSnapshot(
            width=sample.width,
            height=sample.height,
            source_timestamp_ns=sample.source_timestamp_ns,
            session_id=sample.session_id,
            stream_epoch=sample.stream_epoch,
        )
        self.last_depth_by_node[sample.node_id] = depth
        return depth

    def ensure_lowres_pinhole(
        self,
        node_id: str,
        session_id: str,
        stream_epoch: int,
        depth: DepthMapSnapshot,
    ) -> None:
        """Scale reported LiDAR reference intrinsics to one delivered map."""
        key: StreamKey = StreamKey(node_id, session_id, stream_epoch, DEPTH_LIDAR)
        calibration: CalibrationEvent | None = self.calibrations_by_stream.get(key)
        if calibration is None:
            return
        source_pinhole: Pinhole = (*calibration.intrinsics_fx_fy_cx_cy, *calibration.resolution_wh)
        ensure_lowres_pinhole(
            self.recording,
            dual_pinhole_lowres_entity(node_id),
            self.lowres_pinhole_by_node,
            node_id,
            # Preserve exact-pinhole dual deduplication semantics.
            self._scaled_value(source_pinhole, depth),
            source_pinhole,
            (depth.width, depth.height),
        )

    @staticmethod
    def _scaled_value(source_pinhole: Pinhole, depth: DepthMapSnapshot) -> Pinhole:
        """Return the exact scaled pinhole used as the dual dedupe value."""
        fx: float = source_pinhole[0]
        fy: float = source_pinhole[1]
        cx: float = source_pinhole[2]
        cy: float = source_pinhole[3]
        width: int = source_pinhole[4]
        height: int = source_pinhole[5]
        scale_x: float = depth.width / width
        scale_y: float = depth.height / height
        return (fx * scale_x, fy * scale_y, cx * scale_x, cy * scale_y, depth.width, depth.height)

    def replay_depth_geometry(self) -> None:
        """Replay dual depth geometry before mode-specific world state."""
        for node_id, pinhole in sorted(self.lowres_pinhole_by_node.items()):
            self.recording.log(dual_pinhole_lowres_entity(node_id), pinhole_archetype(*pinhole))

    def replay_motion_and_calibrations(self, mode_by_node: dict[str, NodeMode]) -> None:
        """Replay attitude and active stream calibrations."""
        if self._motion_coordinates_logged:
            self.recording.log("video", rr.ViewCoordinates.RIGHT_HAND_Y_UP, static=True)
        for node_id, snapshot in sorted(self.motion_replay_by_node.items()):
            self.recording.set_time("video", duration=snapshot.time_seconds)
            self.recording.log(
                dual_rig_entity(node_id),
                rr.Transform3D(quaternion=rr.Quaternion(xyzw=list(snapshot.quaternion_xyzw))),
            )
        for calibration in self.calibrations_by_stream.values():
            if calibration.stream_id.startswith("video/"):
                mode: NodeMode | None = mode_by_node.get(calibration.node_id)
                if mode is not None and mode.matches_run(calibration.session_id, calibration.stream_epoch):
                    self._log_stream_calibration(calibration)

    def _log_stream_calibration(self, calibration: CalibrationEvent) -> None:
        """Map epoch calibration to one sibling video entity."""
        camera: str = calibration.stream_id.removeprefix("video/")
        camera_path: str = dual_camera_entity(calibration.node_id, camera)
        pinhole_path: str = dual_pinhole_entity(calibration.node_id, camera)
        self.recording.log(pinhole_path, pinhole_archetype(*calibration.intrinsics_fx_fy_cx_cy, *calibration.resolution_wh))
        if calibration.parent_stream_id and calibration.parent_from_camera:
            assert len(calibration.parent_from_camera) == 16, "validated Mat4 invariant"
            parent_camera: str = calibration.parent_stream_id.removeprefix("video/")
            parent_path: str = dual_camera_entity(calibration.node_id, parent_camera)
            matrix_4x4: np.ndarray = np.asarray(calibration.parent_from_camera, dtype=np.float32).reshape((4, 4), order="F")
            self.recording.log(
                camera_path,
                rr.Transform3D(
                    translation=matrix_4x4[:3, 3],
                    mat3x3=matrix_4x4[:3, :3],
                    relation=rr.TransformRelation.ParentFromChild,
                    parent_frame=parent_path,
                    child_frame=camera_path,
                ),
            )
