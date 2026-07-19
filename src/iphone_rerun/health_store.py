"""Atomic coordinator health, calibration, and sample-statistics storage."""

import time
from _thread import LockType
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import replace
from threading import Lock
from typing import Final

from iphone_rerun.admission import allowed_calibration_streams, camera_mode_from_wire
from iphone_rerun.association import AssociationStats
from iphone_rerun.clock_map import ClockSync
from iphone_rerun.node_health import (
    CalibrationAdmission,
    CalibrationLedger,
    CoordinatorHealth,
    CoordinatorHealthState,
    HealthState,
    NodeHealth,
    StreamHealth,
    capabilities_from_proto,
    recording_from_proto,
)
from iphone_rerun.node_registry import (
    NodeConnection,
    NodeRegistry,
    NodeStats,
    ROLLING_SAMPLE_COUNT,
)
from iphone_rerun.samples import CalibrationEvent
from iphone_rerun.status import (
    AppliedStreamStatus,
    CapabilityStatus,
    CaptureStatus,
    RecordingStatus,
    ThermalStatus,
)
from iphone_rerun.streams import CameraMode
from iphone_rerun.v1 import calibration_pb2, capability_pb2, common_pb2, control_pb2


STALL_SECONDS: Final[float] = 2.0
THERMAL_STATE_NAMES: Final[dict[int, ThermalStatus]] = {
    capability_pb2.THERMAL_STATE_NOMINAL: "nominal",
    capability_pb2.THERMAL_STATE_FAIR: "fair",
    capability_pb2.THERMAL_STATE_SERIOUS: "serious",
    capability_pb2.THERMAL_STATE_CRITICAL: "critical",
}


def _rolling_rate(times: deque[float]) -> float:
    """Return the event rate represented by a rolling timestamp window."""
    if len(times) < 2:
        return 0.0
    elapsed: float = times[-1] - times[0]
    if elapsed <= 0.0:
        return 0.0
    return (len(times) - 1) / elapsed


class HealthStore:
    """Own mutable health under the original single atomic snapshot lock."""

    def __init__(self, session_id: str, lock: LockType | None = None) -> None:
        """Create empty process-lifetime health state."""
        self.session_id: str = session_id
        self.lock: LockType = lock or Lock()
        self._health_by_node: dict[str, NodeHealth] = {}
        self._calibrations_by_node: dict[str, CalibrationLedger] = {}
        self._registry: NodeRegistry | None = None
        self._ever_registered_node: bool = False
        self._association_stats: AssociationStats = AssociationStats(0, 0, 0, 0, 0)
        self._logging_dropped_events: int = 0
        self._logging_error: str = ""
        self._capture_status_locked: Callable[[], CaptureStatus] = lambda: CaptureStatus(
            active=False,
            started_at=None,
            capture_id="",
        )
        self._adopt_node_locked: Callable[[str, str], None] = lambda _node_id, _recording_id: None
        self._note_recording_locked: Callable[[str], None] = lambda _recording_id: None
        self._note_estimate_locked: Callable[[str, ClockSync, int], None] = (
            lambda _node_id, _estimate, _receive_ns: None
        )

    def attach_registry(self, registry: NodeRegistry) -> None:
        """Attach the node/statistics owner after mutual wiring is complete."""
        self._registry = registry

    def attach_capture_hooks(
        self,
        *,
        status_locked: Callable[[], CaptureStatus],
        adopt_node_locked: Callable[[str, str], None],
        note_recording_locked: Callable[[str], None],
        note_estimate_locked: Callable[[str, ClockSync, int], None],
    ) -> None:
        """Install capture callbacks that run while ``lock`` is held."""
        self._capture_status_locked = status_locked
        self._adopt_node_locked = adopt_node_locked
        self._note_recording_locked = note_recording_locked
        self._note_estimate_locked = note_estimate_locked

    def register_locked(self, connection: NodeConnection) -> None:
        """Create current-generation health handles while ``lock`` is held."""
        hello: control_pb2.NodeHello = connection.hello
        node_id: str = hello.node_id
        calibrations: CalibrationLedger = CalibrationLedger(session_id=self.session_id)
        calibrations.reset(node_id, self.session_id)
        self._calibrations_by_node[node_id] = calibrations
        self._health_by_node[node_id] = NodeHealth(
            state="connected",
            session_id=self.session_id,
            node_id=node_id,
            model=hello.model,
            camera=camera_mode_from_wire(hello.camera),
            capabilities=capabilities_from_proto(hello.capabilities.streams),
            recording=recording_from_proto(hello.recording),
        )
        self._ever_registered_node = True
        self._adopt_node_locked(node_id, hello.recording.recording_id if hello.recording.active else "")

    def seed_node(
        self,
        health: NodeHealth,
        calibrations: CalibrationLedger | None = None,
    ) -> None:
        """Register a detached node snapshot through the public test/support seam."""
        with self.lock:
            self._health_by_node[health.node_id] = health
            self._calibrations_by_node[health.node_id] = calibrations or CalibrationLedger(
                node_id=health.node_id,
                session_id=self.session_id,
            )
            self._ever_registered_node = True

    def disconnect_locked(self, connection: NodeConnection) -> str:
        """Persist a disconnected health snapshot while ``lock`` is held."""
        node_id: str = connection.hello.node_id
        recording_id: str = connection.hello.recording.recording_id
        health: NodeHealth | None = self._health_by_node.get(node_id)
        if health is not None:
            health.state = "disconnected"
            recording_id = health.recording.recording_id or recording_id
        return recording_id

    def snapshot(self) -> CoordinatorHealth:
        """Return detached per-node snapshots and coordinator derivation."""
        registry: NodeRegistry = self._require_registry()
        nodes: dict[str, NodeHealth] = {}
        streaming_since_by_node: dict[str, float | None] = {}
        with self.lock:
            for node_id, health in self._health_by_node.items():
                snapshot: NodeHealth = replace(health)
                snapshot.streams = {
                    stream_id: replace(stream_health)
                    for stream_id, stream_health in health.streams.items()
                }
                snapshot.capabilities = dict(health.capabilities)
                calibrations: CalibrationLedger | None = self._calibrations_by_node.get(node_id)
                snapshot.calibrations = (
                    {} if calibrations is None else dict(calibrations.calibrations)
                )
                snapshot.applied_configuration = dict(health.applied_configuration)
                self._merge_coordinator_counters(snapshot)
                nodes[node_id] = snapshot
                stats: NodeStats | None = registry.stats(node_id)
                streaming_since_by_node[node_id] = (
                    None if stats is None else stats.streaming_since_monotonic
                )
            capture: CaptureStatus = self._capture_status_locked()
            ever_registered_node: bool = self._ever_registered_node
        now: float = time.monotonic()
        for node_id, snapshot in nodes.items():
            if snapshot.state != "streaming":
                continue
            advancement_time: float | None = snapshot.last_sample_monotonic
            if advancement_time is None:
                advancement_time = streaming_since_by_node.get(node_id)
            if advancement_time is not None and now - advancement_time > STALL_SECONDS:
                snapshot.state = "stalled"
        aggregate_state: CoordinatorHealthState = (
            "waiting"
            if not ever_registered_node
            else "capturing"
            if capture.active
            else "idle"
        )
        return CoordinatorHealth(
            state=aggregate_state,
            session_id=self.session_id,
            capture=capture,
            nodes=nodes,
        )

    def camera_for(self, node_id: str) -> CameraMode | str:
        """Return one node's capture source without building a snapshot."""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            return "" if health is None else health.camera

    def supports_stream(self, node_id: str, stream_id: str) -> bool:
        """Return whether one node truthfully advertises a stream."""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is None:
                return False
            capability: CapabilityStatus | None = health.capabilities.get(stream_id)
            return capability is not None and capability.supported

    def record_association_stats(self, stats: AssociationStats) -> None:
        """Store detached association counters once at coordinator scope."""
        with self.lock:
            self._association_stats = stats

    def record_logging_drops(self, dropped_events: int) -> None:
        """Store disposable live-logging drops once at coordinator scope."""
        with self.lock:
            self._logging_dropped_events = dropped_events

    def record_logging_error(self, message: str) -> None:
        """Store one recoverable visualization failure at coordinator scope."""
        with self.lock:
            self._logging_error = message
            self._logging_dropped_events += 1

    def record_node_error(self, node_id: str, message: str) -> None:
        """Surface one node-specific protocol or transfer error."""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is not None:
                health.last_error = message

    def apply_ack(self, node_id: str, ack: control_pb2.CommandAck) -> None:
        """Publish one acknowledged command state."""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is not None:
                health.last_ack_state = ack.applied_state
                health.last_error = ack.error

    def apply_sync(self, node_id: str, estimate: ClockSync, receive_ns: int) -> None:
        """Atomically publish a clock estimate to health and capture history."""
        registry: NodeRegistry = self._require_registry()
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is not None:
                health.sync = estimate
            stats: NodeStats | None = registry.stats(node_id)
            if stats is not None:
                registry.replace_stats(
                    node_id,
                    replace(
                        stats,
                        sync_samples=estimate.samples,
                        last_sync_coordinator_ns=receive_ns,
                    ),
                )
            self._note_estimate_locked(node_id, estimate, receive_ns)

    def apply_calibration(
        self,
        node_id: str,
        report: calibration_pb2.CalibrationReport,
    ) -> tuple[CalibrationEvent, ...]:
        """Validate and publish one epoch-scoped camera-rig report."""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            calibrations: CalibrationLedger | None = self._calibrations_by_node.get(node_id)
            if health is None or calibrations is None:
                return ()
            supported_streams: frozenset[str] = frozenset(
                stream_id
                for stream_id, capability in health.capabilities.items()
                if capability.supported
            )
            allowed_streams: frozenset[str] = allowed_calibration_streams(
                health.camera,
                supported_streams,
            )
            admission: CalibrationAdmission = calibrations.accept(report, allowed_streams)
            health.observed_drops += admission.rejected_count
            if admission.rejection_reasons:
                health.last_error = admission.rejection_reasons[-1]
            return admission.events

    def apply_configuration(
        self,
        node_id: str,
        applied: capability_pb2.AppliedConfiguration,
    ) -> None:
        """Store one complete token-gated applied configuration."""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is not None:
                health.applied_configuration = self._validated_configuration_locked(
                    health,
                    applied.streams,
                )

    def apply_status(self, node_id: str, status: control_pb2.NodeStatus) -> str:
        """Apply one node-owned health update and return a recording to persist."""
        state_names: dict[int, HealthState] = {
            control_pb2.NODE_STATE_READY: "ready",
            control_pb2.NODE_STATE_STREAMING: "streaming",
            control_pb2.NODE_STATE_ERROR: "error",
        }
        registry: NodeRegistry = self._require_registry()
        recording_to_persist: str = ""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            calibrations: CalibrationLedger | None = self._calibrations_by_node.get(node_id)
            if health is None or calibrations is None:
                return ""
            previous_state: HealthState = health.state
            previous_recording: RecordingStatus = health.recording
            updated_recording: RecordingStatus = recording_from_proto(status.recording)
            if (
                previous_recording.active
                and previous_recording.recording_id
                and (
                    not updated_recording.active
                    or updated_recording.recording_id != previous_recording.recording_id
                )
            ):
                recording_to_persist = previous_recording.recording_id
            health.state = state_names.get(status.state, "connected")
            calibrations.observe_epoch(self.session_id, status.stream_epoch)
            health.stream_epoch = status.stream_epoch
            health.last_sequence = status.last_sequence
            health.local_drops = status.local_drops
            health.last_capture_to_send_ns = status.last_capture_to_send_ns
            health.last_error = status.last_error
            health.thermal_state = THERMAL_STATE_NAMES.get(status.thermal_state, "unspecified")
            health.battery_level = status.battery_level
            health.recording = updated_recording
            if updated_recording.active and updated_recording.recording_id:
                self._note_recording_locked(updated_recording.recording_id)
            health.applied_configuration = self._validated_configuration_locked(
                health,
                status.applied_configuration.streams,
            )
            for stream_health in health.streams.values():
                stream_health.local_drops = 0
                stream_health.queue_depth = 0
                stream_health.reported_rate_hz = 0.0
            telemetry: capability_pb2.StreamTelemetry
            for telemetry in status.streams:
                capability: CapabilityStatus | None = health.capabilities.get(telemetry.stream_id)
                if capability is None or not capability.supported:
                    continue
                stream_health: StreamHealth = health.streams.setdefault(
                    telemetry.stream_id,
                    StreamHealth(),
                )
                stream_health.local_drops = telemetry.local_drops
                stream_health.queue_depth = telemetry.queue_depth
                stream_health.reported_rate_hz = telemetry.rate_hz
            stats: NodeStats | None = registry.stats(node_id)
            if health.state == "streaming" and previous_state != "streaming":
                if stats is not None:
                    registry.replace_stats(
                        node_id,
                        replace(stats, streaming_since_monotonic=time.monotonic()),
                    )
            elif health.state != "streaming" and stats is not None:
                registry.replace_stats(
                    node_id,
                    replace(stats, streaming_since_monotonic=None),
                )
        return recording_to_persist

    def admission_context(self, node_id: str, stream_id: str) -> tuple[str, str, bool] | None:
        """Return identity, recording, and capability data for admission."""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is None:
                return None
            capability: CapabilityStatus | None = health.capabilities.get(stream_id)
            return (
                health.node_id,
                health.recording.recording_id,
                capability is not None and capability.supported,
            )

    def record_rejection(
        self,
        node_id: str,
        identity: common_pb2.SampleIdentity,
        *,
        unsupported: bool,
    ) -> None:
        """Account for one nonfatal rejected sample."""
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is None:
                return
            health.observed_drops += 1
            if unsupported:
                expected_health: StreamHealth | None = health.streams.get(identity.stream_id)
                if expected_health is not None:
                    expected_health.observed_drops += 1
            else:
                self._stream_health(health, identity).observed_drops += 1

    def record_accepted_sample(
        self,
        identity: common_pb2.SampleIdentity,
        receive_monotonic: float,
        gap: int,
        keyframe: bool = False,
        capture_to_send_ns: int | None = None,
    ) -> None:
        """Update per-stream health and video-only flat health fields."""
        registry: NodeRegistry = self._require_registry()
        node_id: str = identity.node_id
        is_video: bool = identity.stream_id.startswith("video/")
        with self.lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            stats: NodeStats | None = registry.stats(node_id)
            calibrations: CalibrationLedger | None = self._calibrations_by_node.get(node_id)
            if health is None or stats is None:
                return
            if is_video:
                stats.sample_times.append(receive_monotonic)
            stream_times: deque[float] = stats.stream_sample_times.setdefault(
                identity.stream_id,
                deque(maxlen=ROLLING_SAMPLE_COUNT),
            )
            stream_times.append(receive_monotonic)
            rate_hz: float = _rolling_rate(stats.sample_times)
            stream_rate_hz: float = _rolling_rate(stream_times)
            if is_video and capture_to_send_ns is not None:
                stats.capture_to_send_ms.append(capture_to_send_ns / 1_000_000.0)
            stream_health: StreamHealth = self._stream_health(health, identity)
            stream_health.stream_epoch = identity.stream_epoch
            stream_health.last_sequence = identity.sequence
            stream_health.sample_count += 1
            stream_health.keyframe_count += int(keyframe)
            stream_health.observed_drops += gap
            stream_health.last_sample_monotonic = receive_monotonic
            stream_health.approx_rate_hz = stream_rate_hz
            health.observed_drops += gap
            if is_video:
                if calibrations is not None:
                    calibrations.observe_epoch(self.session_id, identity.stream_epoch)
                health.stream_epoch = identity.stream_epoch
                health.last_sequence = identity.sequence
                health.sample_count += 1
                health.keyframe_count += int(keyframe)
                health.last_sample_monotonic = receive_monotonic
                health.approx_rate_hz = rate_hz
                if capture_to_send_ns is not None:
                    health.last_capture_to_send_ns = capture_to_send_ns
                    health.capture_to_send_ms_mean = sum(stats.capture_to_send_ms) / len(
                        stats.capture_to_send_ms
                    )
                    health.capture_to_send_ms_max = max(stats.capture_to_send_ms)

    def report_health_locked(self) -> dict[str, NodeHealth]:
        """Return lock-owned health for immutable report snapshot construction."""
        return self._health_by_node

    def _validated_configuration_locked(
        self,
        health: NodeHealth,
        streams: Iterable[capability_pb2.AppliedStreamConfig],
    ) -> dict[str, AppliedStreamStatus]:
        """Validate node-reported applied state against advertised capability."""
        validated: dict[str, AppliedStreamStatus] = {}
        for stream in streams:
            capability: CapabilityStatus | None = health.capabilities.get(stream.stream_id)
            if capability is None:
                continue
            validated[stream.stream_id] = AppliedStreamStatus(
                enabled=stream.enabled and capability.supported,
                supported=capability.supported,
                detail=capability.detail or stream.detail,
            )
        return validated

    def _merge_coordinator_counters(self, health: NodeHealth) -> None:
        """Merge coordinator-wide counters into one detached node snapshot."""
        stats: AssociationStats = self._association_stats
        health.association_matches = stats.matches
        health.association_video_orphans = stats.video_orphans
        health.association_pose_orphans = stats.pose_orphans
        health.association_video_evictions = stats.video_evictions
        health.association_pose_evictions = stats.pose_evictions
        health.logging_dropped_events = self._logging_dropped_events
        if self._logging_error:
            health.last_error = self._logging_error

    @staticmethod
    def _stream_health(
        health: NodeHealth,
        identity: common_pb2.SampleIdentity,
    ) -> StreamHealth:
        """Return mutable health for an identity while the health lock is held."""
        return health.streams.setdefault(identity.stream_id, StreamHealth())

    def _require_registry(self) -> NodeRegistry:
        """Return the attached registry or fail a wiring error explicitly."""
        if self._registry is None:
            raise RuntimeError("health store has no node registry")
        return self._registry
