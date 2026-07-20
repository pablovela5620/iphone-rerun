"""Typed coordinator health state and calibration lifecycle."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from iphone_rerun.samples import CalibrationEvent
from iphone_rerun.sample_validation import validate_camera_calibration
from iphone_rerun.status import (
    AppliedStreamStatus,
    CalibrationStatus,
    CaptureStatus,
    CapabilityStatus,
    RecordingStatus,
    NodeStatus,
    StreamStatus,
    SyncStatus,
    ThermalStatus,
)
from iphone_rerun.streams import CameraMode
from iphone_rerun.v1 import calibration_pb2, capability_pb2, control_pb2

HealthState: TypeAlias = Literal[
    "disconnected", "connected", "ready", "streaming", "stalled", "error"
]
CoordinatorHealthState: TypeAlias = Literal["waiting", "capturing", "idle"]


@dataclass(slots=True)
class StreamHealth:
    """Observable sequence and receive health for one logical stream."""

    stream_epoch: int = 0
    """Most recent accepted stream epoch."""
    last_sequence: int = 0
    """Most recent accepted sequence."""
    sample_count: int = 0
    """Accepted samples in this coordinator session."""
    keyframe_count: int = 0
    """Accepted keyframes; always zero for non-video streams."""
    observed_drops: int = 0
    """Sequence gaps, duplicates, and stale-session samples."""
    last_sample_monotonic: float | None = None
    """Coordinator receive time of the latest accepted sample."""
    approx_rate_hz: float = 0.0
    """Approximate receive rate over the rolling stream window."""
    local_drops: int = 0
    """Node-reported bounded-queue drops for this stream."""
    queue_depth: int = 0
    """Latest node-reported queue depth."""
    reported_rate_hz: float = 0.0
    """Latest node-reported production rate."""

    def to_status(self, now: float) -> StreamStatus:
        """Build the published status model at coordinator time ``now``."""
        return StreamStatus(
            stream_epoch=self.stream_epoch,
            last_sequence=self.last_sequence,
            sample_count=self.sample_count,
            approx_rate_hz=self.approx_rate_hz,
            observed_drops=self.observed_drops,
            last_frame_age_seconds=(
                None
                if self.last_sample_monotonic is None
                else max(0.0, now - self.last_sample_monotonic)
            ),
            local_drops=self.local_drops,
            queue_depth=self.queue_depth,
            reported_rate_hz=self.reported_rate_hz,
        )


def _empty_recording() -> RecordingStatus:
    """Return the default node-owned recording state."""
    return RecordingStatus(
        recording_id="",
        active=False,
        segment_index=0,
        incomplete=False,
        detail="",
    )


@dataclass(slots=True)
class NodeHealth:
    """Observable coordinator snapshot for one persistent node."""

    state: HealthState = "disconnected"
    """Coordinator-derived lifecycle state."""
    session_id: str = ""
    """Coordinator process session identifier."""
    node_id: str = ""
    """Stable sensor-node identifier."""
    model: str = ""
    """Device model reported during handshake."""
    camera: CameraMode | str = ""
    """Capture source reported during handshake."""
    stream_epoch: int = 0
    """Most recent stream epoch."""
    last_sequence: int = 0
    """Most recent accepted or reported sequence."""
    sample_count: int = 0
    """Accepted samples in this coordinator session."""
    keyframe_count: int = 0
    """Accepted keyframes in this coordinator session."""
    last_sample_monotonic: float | None = None
    """Coordinator receive time of the latest accepted sample."""
    approx_rate_hz: float = 0.0
    """Approximate receive rate over the rolling sample window."""
    local_drops: int = 0
    """Node-reported bounded-queue drops for the active epoch."""
    observed_drops: int = 0
    """Sequence gaps and stale-session samples observed by coordinator."""
    last_capture_to_send_ns: int = 0
    """Latest node-reported capture-to-send latency."""
    last_error: str = ""
    """Latest node or protocol error."""
    last_ack_state: int = control_pb2.NODE_STATE_UNSPECIFIED
    """Node state from the latest matching command acknowledgement."""
    capture_to_send_ms_mean: float = 0.0
    """Rolling mean node capture-to-send latency in milliseconds."""
    capture_to_send_ms_max: float = 0.0
    """Rolling maximum node capture-to-send latency in milliseconds."""
    streams: dict[str, StreamHealth] = field(default_factory=dict)
    """Per-logical-stream receive and sequence health."""
    capabilities: dict[str, CapabilityStatus] = field(default_factory=dict)
    """Capabilities advertised by the current node."""
    calibrations: dict[str, CalibrationStatus] = field(default_factory=dict)
    """Latest reported calibration keyed by stream id."""
    applied_configuration: dict[str, AppliedStreamStatus] = field(default_factory=dict)
    """Latest full applied stream configuration."""
    thermal_state: ThermalStatus = "unspecified"
    """Latest node-reported thermal state mapped at the protobuf boundary."""
    battery_level: float = -1.0
    """Battery fraction, or negative one when unavailable."""
    association_matches: int = 0
    """Exact ARKit video/pose capture-key matches."""
    association_video_orphans: int = 0
    """Currently pending ARKit video samples without pose."""
    association_pose_orphans: int = 0
    """Currently pending ARKit pose samples without video."""
    association_video_evictions: int = 0
    """Video orphans evicted from bounded verification state."""
    association_pose_evictions: int = 0
    """Pose orphans evicted from bounded verification state."""
    logging_dropped_events: int = 0
    """Disposable live-logging events dropped by the coordinator worker."""
    recording: RecordingStatus = field(default_factory=_empty_recording)
    """Latest node-owned device-local recording state."""
    sync: SyncStatus = field(default_factory=SyncStatus)
    """Latest node-source to coordinator clock mapping."""

    def last_frame_age_seconds(self, now: float) -> float | None:
        """Return elapsed time since the latest accepted sample."""
        if self.last_sample_monotonic is None:
            return None
        return max(0.0, now - self.last_sample_monotonic)

    def to_status(
        self,
        now: float,
        *,
        receive_to_viewer_ms_mean: float,
        receive_to_viewer_ms_max: float,
    ) -> NodeStatus:
        """Build the published node model without merging internal ownership."""
        return NodeStatus(
            state=self.state,
            model=self.model,
            camera=str(self.camera),
            stream_epoch=self.stream_epoch,
            last_sequence=self.last_sequence,
            sample_count=self.sample_count,
            keyframe_count=self.keyframe_count,
            last_frame_age_seconds=self.last_frame_age_seconds(now),
            approx_rate_hz=self.approx_rate_hz,
            local_drops=self.local_drops,
            observed_drops=self.observed_drops,
            capture_to_send_ms_mean=self.capture_to_send_ms_mean,
            capture_to_send_ms_max=self.capture_to_send_ms_max,
            receive_to_viewer_ms_mean=receive_to_viewer_ms_mean,
            receive_to_viewer_ms_max=receive_to_viewer_ms_max,
            last_error=self.last_error,
            streams={
                stream_id: stream_health.to_status(now)
                for stream_id, stream_health in self.streams.items()
            },
            capabilities=dict(self.capabilities),
            applied_configuration=dict(self.applied_configuration),
            thermal_state=self.thermal_state,
            battery_level=self.battery_level,
            recording=self.recording,
            sync=self.sync,
            association_matches=self.association_matches,
            association_video_orphans=self.association_video_orphans,
            association_pose_orphans=self.association_pose_orphans,
            association_video_evictions=self.association_video_evictions,
            association_pose_evictions=self.association_pose_evictions,
            logging_dropped_events=self.logging_dropped_events,
            calibrations=dict(self.calibrations),
        )


@dataclass(frozen=True, slots=True)
class CoordinatorHealth:
    """Detached aggregate coordinator health snapshot."""

    state: CoordinatorHealthState
    """Coordinator aggregate: waiting, capturing, or idle."""
    session_id: str
    """Coordinator process session identifier."""
    capture: CaptureStatus
    """Coordinator-owned capture boundary."""
    nodes: dict[str, NodeHealth]
    """Persistent per-node snapshots keyed by stable node identifier."""


def recording_from_proto(recording: control_pb2.RecordingState) -> RecordingStatus:
    """Map a protobuf recording state into the status record boundary."""
    return RecordingStatus(
        recording_id=recording.recording_id,
        active=recording.active,
        segment_index=recording.segment_index,
        incomplete=recording.incomplete,
        detail=recording.detail,
    )


def capabilities_from_proto(
    streams: Iterable[capability_pb2.StreamCapability],
) -> dict[str, CapabilityStatus]:
    """Map protobuf capabilities into status records keyed by stream id."""
    return {
        stream.stream_id: CapabilityStatus(
            supported=stream.supported,
            detail=stream.detail,
        )
        for stream in streams
    }


def applied_from_proto(
    streams: Iterable[capability_pb2.AppliedStreamConfig],
) -> dict[str, AppliedStreamStatus]:
    """Map protobuf applied-stream values into status records."""
    return {
        stream.stream_id: AppliedStreamStatus(
            enabled=stream.enabled,
            supported=stream.supported,
            detail=stream.detail,
        )
        for stream in streams
    }


@dataclass(frozen=True, slots=True)
class CalibrationAdmission:
    """Accepted calibration events and the number of rejected cameras."""

    events: tuple[CalibrationEvent, ...]
    """Validated calibration events in report order."""
    rejected_count: int
    """Number of rejected camera entries."""
    rejection_reasons: tuple[str, ...] = ()
    """Human-readable reasons for rejected report entries."""


@dataclass(slots=True)
class CalibrationLedger:
    """Own epoch-scoped calibration validation and pruning."""

    calibrations: dict[str, CalibrationStatus] = field(default_factory=dict)
    """Latest accepted calibration keyed by stream id."""
    node_id: str = ""
    """Node whose reports may be accepted."""
    session_id: str = ""
    """Coordinator session whose reports may be accepted."""
    stream_epoch: int = 0
    """Most recent status or video epoch observed by health."""

    def reset(self, node_id: str, session_id: str) -> None:
        """Reset calibration state for a newly admitted Control hello."""
        self.calibrations.clear()
        self.node_id = node_id
        self.session_id = session_id
        self.stream_epoch = 0

    def observe_epoch(self, session_id: str, epoch: int) -> None:
        """Prune calibrations that do not belong to the observed epoch."""
        if epoch != self.stream_epoch:
            retained: dict[str, CalibrationStatus] = {
                stream_id: calibration
                for stream_id, calibration in self.calibrations.items()
                if calibration.session_id == session_id
                and calibration.stream_epoch == epoch
            }
            self.calibrations.clear()
            self.calibrations.update(retained)
        self.stream_epoch = epoch

    def accept(
        self,
        report: calibration_pb2.CalibrationReport,
        allowed_streams: frozenset[str],
    ) -> CalibrationAdmission:
        """Validate and retain one epoch-scoped camera-rig report."""
        if (
            report.node_id != self.node_id
            or report.session_id != self.session_id
            or report.stream_epoch < self.stream_epoch
        ):
            return CalibrationAdmission(
                events=(),
                rejected_count=len(report.cameras),
                rejection_reasons=("calibration report identity or epoch is invalid",),
            )
        events: list[CalibrationEvent] = []
        rejected_count: int = 0
        rejection_reasons: list[str] = []
        for camera in report.cameras:
            if camera.stream_id not in allowed_streams:
                rejected_count += 1
                rejection_reasons.append(
                    f"calibration {camera.stream_id} is not an allowed stream"
                )
                continue
            validation_reason: str | None = validate_camera_calibration(camera)
            if validation_reason is not None:
                rejected_count += 1
                rejection_reasons.append(validation_reason)
                continue
            event: CalibrationEvent = CalibrationEvent.from_camera_proto(
                camera,
                node_id=report.node_id,
                session_id=report.session_id,
                stream_epoch=report.stream_epoch,
            )
            intrinsics: tuple[float, float, float, float] = event.intrinsics_fx_fy_cx_cy
            resolution: tuple[int, int] = event.resolution_wh
            self.calibrations[camera.stream_id] = CalibrationStatus(
                session_id=report.session_id,
                stream_epoch=report.stream_epoch,
                fx=intrinsics[0],
                fy=intrinsics[1],
                cx=intrinsics[2],
                cy=intrinsics[3],
                width=resolution[0],
                height=resolution[1],
                parent_stream_id=event.parent_stream_id,
                parent_from_camera=event.parent_from_camera,
                calibration_id=event.calibration_id,
            )
            events.append(event)
        return CalibrationAdmission(
            events=tuple(events),
            rejected_count=rejected_count,
            rejection_reasons=tuple(rejection_reasons),
        )
