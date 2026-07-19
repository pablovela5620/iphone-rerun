"""Dual-camera rig calibration, motion, depth geometry, and replay logging."""

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import rerun as rr
from simplecv.camera_parameters import Extrinsics

from iphone_rerun.camera_geometry import (
    NodeMode,
    Pinhole,
    StreamKey,
    calibration_key,
    pinhole_archetype,
    pinhole_parameters,
    scaled_pinhole,
)
from iphone_rerun.samples import CalibrationEvent, DepthSampleEvent, MotionAttitudeEvent, VideoSampleEvent
from iphone_rerun.rig_schema import RigRegistry
from iphone_rerun.streams import (
    DEPTH_LIDAR,
    dual_camera_entity,
    dual_pinhole_entity,
    dual_pinhole_lowres_entity,
    dual_rig_entity,
)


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
    control_generation: int
    """Control connection generation owning the map."""

    def matches_run(self, session_id: str, control_generation: int, stream_epoch: int) -> bool:
        """Return whether calibration and depth metadata share a run."""
        return (
            self.session_id == session_id
            and self.control_generation == control_generation
            and self.stream_epoch == stream_epoch
        )


@dataclass(slots=True)
class DualRigLogger:
    """Own all per-recording dual-rig state.

    The facade invokes every method while holding its single recording lock.
    """

    recording: Any
    """Recording receiving dual-rig archetypes."""
    rigs: RigRegistry
    """Recording-local node-to-rig path mapping."""
    calibrations_by_stream: dict[StreamKey, CalibrationEvent] = field(default_factory=dict)
    """Epoch-scoped camera calibration for late-joining viewers."""
    _logged_calibrations_by_stream: dict[StreamKey, CalibrationEvent] = field(default_factory=dict)
    """Last temporal calibration emitted per exact stream."""
    lowres_pinhole_by_node: dict[str, Pinhole] = field(default_factory=dict)
    """Latest calibrated LiDAR pinhole per node."""
    last_depth_by_node: dict[str, DepthMapSnapshot] = field(default_factory=dict)
    """Latest payload-free LiDAR map metadata per node."""

    def reset(self, recording: Any) -> None:
        """Reset recording-scoped state and switch the recording sink."""
        self.recording = recording
        self.calibrations_by_stream.clear()
        self._logged_calibrations_by_stream.clear()
        self.lowres_pinhole_by_node.clear()
        self.last_depth_by_node.clear()

    def clear_motion_replay(self, node_id: str) -> None:
        """Retain the legacy transition seam; dual rigs have no motion replay."""

    def log_motion_pose(self, sample: MotionAttitudeEvent, time_seconds: float) -> None:
        """Ignore CoreMotion attitude because dual rigs are static before alignment."""

    def reset_run(self, node_id: str) -> None:
        """Discard calibrations and depth state owned by a superseded node run."""
        self.calibrations_by_stream = {
            key: value for key, value in self.calibrations_by_stream.items() if key.node_id != node_id
        }
        self._logged_calibrations_by_stream = {
            key: value for key, value in self._logged_calibrations_by_stream.items() if key.node_id != node_id
        }
        self.lowres_pinhole_by_node.pop(node_id, None)
        self.last_depth_by_node.pop(node_id, None)

    def cache_calibration(self, calibration: CalibrationEvent) -> DepthMapSnapshot | None:
        """Cache calibration and return matching depth metadata for backfill."""
        key: StreamKey = StreamKey(
            calibration.node_id,
            calibration.session_id,
            calibration.stream_epoch,
            calibration.control_generation,
            calibration.stream_id,
        )
        self.calibrations_by_stream[key] = calibration
        if calibration.stream_id != DEPTH_LIDAR:
            return None
        depth: DepthMapSnapshot | None = self.last_depth_by_node.get(calibration.node_id)
        if depth is not None and depth.matches_run(
            calibration.session_id,
            calibration.control_generation,
            calibration.stream_epoch,
        ):
            return depth
        return None

    def log_calibration_if_active(self, calibration: CalibrationEvent, mode_by_node: dict[str, NodeMode]) -> None:
        """Log a cached video calibration when its node run is active."""
        if calibration.stream_id == DEPTH_LIDAR:
            return
        key: StreamKey = StreamKey(
            calibration.node_id,
            calibration.session_id,
            calibration.stream_epoch,
            calibration.control_generation,
            calibration.stream_id,
        )
        mode: NodeMode | None = mode_by_node.get(calibration.node_id)
        if mode is not None and mode.matches_run(
            calibration.session_id,
            calibration.control_generation,
            calibration.stream_epoch,
        ):
            if self._logged_calibrations_by_stream.get(key) != calibration:
                self._log_stream_calibration(calibration)
                self._logged_calibrations_by_stream[key] = calibration

    def log_video_calibration(self, sample: VideoSampleEvent) -> None:
        """Emit calibration immediately before its first matching video sample."""
        key: StreamKey = StreamKey(
            sample.node_id,
            sample.session_id,
            sample.stream_epoch,
            sample.control_generation,
            sample.stream_id,
        )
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
            control_generation=sample.control_generation,
        )
        self.last_depth_by_node[sample.node_id] = depth
        return depth

    def ensure_lowres_pinhole(
        self,
        node_id: str,
        session_id: str,
        control_generation: int,
        stream_epoch: int,
        depth: DepthMapSnapshot,
    ) -> None:
        """Scale reported LiDAR reference intrinsics to one delivered map."""
        key: StreamKey = StreamKey(node_id, session_id, stream_epoch, control_generation, DEPTH_LIDAR)
        calibration: CalibrationEvent | None = self.calibrations_by_stream.get(key)
        if calibration is None:
            return
        source_pinhole: Pinhole = pinhole_parameters(
            "wide",
            *calibration.intrinsics_fx_fy_cx_cy,
            *calibration.resolution_wh,
        )
        lowres_pinhole: Pinhole = scaled_pinhole(source_pinhole, depth.width, depth.height)
        existing_pinhole: Pinhole | None = self.lowres_pinhole_by_node.get(node_id)
        if existing_pinhole is None or calibration_key(existing_pinhole) != calibration_key(lowres_pinhole):
            rig_id: str = self.rigs.descriptor(node_id).entity_id
            self.recording.log(dual_pinhole_lowres_entity(rig_id), pinhole_archetype(lowres_pinhole))
            self.lowres_pinhole_by_node[node_id] = lowres_pinhole

    def replay_depth_geometry(self) -> None:
        """Replay dual depth geometry before mode-specific world state."""
        for node_id, pinhole in sorted(self.lowres_pinhole_by_node.items()):
            rig_id: str = self.rigs.descriptor(node_id).entity_id
            self.recording.log(dual_pinhole_lowres_entity(rig_id), pinhole_archetype(pinhole))

    def replay_motion_and_calibrations(self, mode_by_node: dict[str, NodeMode]) -> None:
        """Replay active calibrations; dual rigs remain implicitly static."""
        for calibration in self.calibrations_by_stream.values():
            if calibration.stream_id.startswith("video/"):
                mode: NodeMode | None = mode_by_node.get(calibration.node_id)
                if mode is not None and mode.matches_run(
                    calibration.session_id,
                    calibration.control_generation,
                    calibration.stream_epoch,
                ):
                    self._log_stream_calibration(calibration)

    def _log_stream_calibration(self, calibration: CalibrationEvent) -> None:
        """Map epoch calibration to one sibling video entity."""
        camera: str = calibration.stream_id.removeprefix("video/")
        rig_id: str = self.rigs.descriptor(calibration.node_id).entity_id
        camera_path: str = dual_camera_entity(rig_id, camera)
        pinhole_path: str = dual_pinhole_entity(rig_id, camera)
        camera_index: int = 1 if camera == "ultrawide" else 0
        extrinsics: Extrinsics | None = None
        matrix_4x4: np.ndarray | None = None
        if calibration.parent_stream_id and calibration.parent_from_camera:
            assert len(calibration.parent_from_camera) == 16, "validated Mat4 invariant"
            matrix_4x4 = np.asarray(calibration.parent_from_camera, dtype=np.float64).reshape((4, 4), order="F")
            extrinsics = Extrinsics(
                world_R_cam=matrix_4x4[:3, :3],
                world_t_cam=matrix_4x4[:3, 3],
            )
        pinhole: Pinhole = pinhole_parameters(
            camera,
            *calibration.intrinsics_fx_fy_cx_cy,
            *calibration.resolution_wh,
            extrinsics=extrinsics,
        )
        self.rigs.set_camera(calibration.node_id, camera_index, camera, pinhole)
        self.recording.log(pinhole_path, pinhole_archetype(pinhole))
        if matrix_4x4 is not None:
            parent_path: str = dual_rig_entity(rig_id)
            self.recording.log(
                camera_path,
                rr.Transform3D(
                    translation=matrix_4x4[:3, 3],
                    mat3x3=matrix_4x4[:3, :3],
                    relation=rr.TransformRelation.ParentFromChild,
                    parent_frame=parent_path,
                    child_frame=camera_path,
                ),
                static=True,
            )
