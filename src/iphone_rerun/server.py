"""Async gRPC coordinator for the V6 sensor protocol."""

import asyncio
import time
from _thread import LockType
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import Any, Final, Protocol, TypeVar
from uuid import uuid4

import grpc

from iphone_rerun.admission import (
    Admission,
    AdmissionLedger,
    ControlFence,
    Rejection,
    StreamName,
    allowed_calibration_streams,
    camera_mode_from_wire,
)
from iphone_rerun.association import AssociationStats
from iphone_rerun.clock_map import ClockRegistry
from iphone_rerun.node_health import (
    CalibrationAdmission,
    CalibrationLedger,
    CoordinatorHealth,
    HealthState,
    NodeHealth,
    StreamHealth,
    capabilities_from_proto,
    recording_from_proto,
)
from iphone_rerun.observations import (
    LiveObservationSidecar,
    ObservedIdentity,
    read_live_observations,
    write_live_observations,
)
from iphone_rerun.samples import (
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
    pose_event_from_proto,
)
from iphone_rerun.sample_validation import (
    validate_depth_sample,
    validate_image_layout,
    validate_pose_sample,
)
from iphone_rerun.status import (
    AppliedStreamStatus,
    CaptureStatus,
    CapabilityStatus,
    RecordingStatus,
    SyncStatus,
    ThermalStatus,
)
from iphone_rerun.streams import (
    CameraMode,
)
from iphone_rerun.sync_report import SyncReport, build_sync_report, write_sync_report
from iphone_rerun.transfer_server import TransferServicer
from iphone_rerun.time_sync import TimeSyncEngine, TimeSyncEstimate
from iphone_rerun.v1 import (
    capability_pb2,
    calibration_pb2,
    common_pb2,
    control_pb2,
    depth_pb2,
    imu_pb2,
    pose_pb2,
    service_pb2_grpc,
    transfer_pb2_grpc,
    video_pb2,
)

DEFAULT_COORDINATOR_PORT: Final[int] = 50051
STALL_SECONDS: Final[float] = 2.0
ROLLING_SAMPLE_COUNT: Final[int] = 120
THERMAL_STATE_NAMES: Final[dict[int, ThermalStatus]] = {
    capability_pb2.THERMAL_STATE_NOMINAL: "nominal",
    capability_pb2.THERMAL_STATE_FAIR: "fair",
    capability_pb2.THERMAL_STATE_SERIOUS: "serious",
    capability_pb2.THERMAL_STATE_CRITICAL: "critical",
}
TIME_SYNC_BURST_COUNT: Final[int] = 8
TIME_SYNC_BURST_INTERVAL_SECONDS: Final[float] = 0.1
TIME_SYNC_REFRESH_SECONDS: Final[float] = 30.0


@dataclass(slots=True)
class NodeConnection:
    """Live Control ownership and reliable outbound state for one node."""

    token: str
    """Opaque identity of this Control stream generation."""
    queue: asyncio.Queue[control_pb2.CoordinatorMessage]
    """Reliable messages awaiting delivery to this node."""
    pending_commands: set[str] = field(default_factory=set)
    """Command identifiers whose acknowledgements remain outstanding."""
    pending_configurations: set[str] = field(default_factory=set)
    """Configuration identifiers awaiting matching acknowledgements."""
    peer: str = ""
    """gRPC transport peer shared by this node's data streams."""
    hello: control_pb2.NodeHello = field(default_factory=control_pb2.NodeHello)
    """Latest validated handshake metadata for this node."""
    generation: int = 0
    """Process-monotonic Control generation used by data fencing."""
    time_sync: TimeSyncEngine = field(default_factory=TimeSyncEngine)
    """Bounded pure-logic time synchronization engine."""
    pending_time_pings: dict[str, tuple[int, int]] = field(default_factory=dict)
    """Probe identifiers mapped to refresh id and coordinator send time."""
    sync_task: asyncio.Task[None] | None = None
    """Burst and periodic ping producer owned by this connection."""


class IdentitySample(Protocol):
    """Structural boundary shared by all streamed sample protobufs."""

    identity: common_pb2.SampleIdentity
    """Protocol identity carried by the sample."""


SampleT = TypeVar("SampleT", bound=IdentitySample)
EventT = TypeVar("EventT")
SummaryT = TypeVar("SummaryT")


def _rolling_rate(times: deque[float]) -> float:
    """Return the event rate represented by a rolling timestamp window."""
    if len(times) < 2:
        return 0.0
    elapsed: float = times[-1] - times[0]
    if elapsed <= 0.0:
        return 0.0
    return (len(times) - 1) / elapsed




class CoordinatorServer(service_pb2_grpc.CoordinatorServiceServicer):
    """V6 coordinator service and its process-lifetime session state."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_COORDINATOR_PORT,
        on_sample: Callable[[VideoSampleEvent], None] | None = None,
        on_pose: Callable[[PoseSampleEvent], None] | None = None,
        on_imu: Callable[[ImuSampleEvent], None] | None = None,
        on_depth: Callable[[DepthSampleEvent], None] | None = None,
        on_confidence: Callable[[ConfidenceSampleEvent], None] | None = None,
        on_calibration: Callable[[CalibrationEvent], None] | None = None,
        on_capture_start: Callable[[Sequence[CameraMode | str]], bool] | None = None,
        auto_start: bool = False,
        transfer_root: Path = Path("coordinator-recordings"),
        clock_registry: ClockRegistry | None = None,
    ) -> None:
        """Configure an unstarted coordinator.

        Args:
            host: Interface on which to listen.
            port: TCP port, or zero for an ephemeral loopback-test port.
            on_sample: Synchronous callback for each accepted domain event.
            on_pose: Synchronous callback for each accepted pose event.
            on_imu: Synchronous callback for each accepted IMU event.
            on_depth: Synchronous callback for each accepted depth event.
            on_confidence: Synchronous callback for each accepted confidence event.
            on_calibration: Synchronous callback for each valid camera calibration.
            on_capture_start: Synchronous callback receiving connected camera
                modes once immediately before each session-scoped START.
            auto_start: Whether a valid hello is immediately followed by START.
            transfer_root: Durable staging and accepted-segment root.
            clock_registry: Shared viewer clock mapping registry.
        """
        self._host: str = host
        self._requested_port: int = port
        self._bound_port: int | None = None
        self._on_sample: Callable[[VideoSampleEvent], None] = on_sample or (lambda _event: None)
        self._on_pose: Callable[[PoseSampleEvent], None] = on_pose or (lambda _event: None)
        self._on_imu: Callable[[ImuSampleEvent], None] = on_imu or (lambda _event: None)
        self._on_depth: Callable[[DepthSampleEvent], None] = on_depth or (lambda _event: None)
        self._on_confidence: Callable[[ConfidenceSampleEvent], None] = on_confidence or (lambda _event: None)
        self._on_calibration: Callable[[CalibrationEvent], None] = on_calibration or (lambda _event: None)
        self._on_capture_start: Callable[[Sequence[CameraMode | str]], bool] = on_capture_start or (
            lambda _cameras: True
        )
        self.auto_start: bool = auto_start
        self.transfer: TransferServicer = TransferServicer(
            transfer_root,
            on_error=self._record_transfer_error,
        )
        self._transfer_root: Path = transfer_root
        self._observation_root: Path = transfer_root / "observations"
        self.session_id: str = uuid4().hex
        self.clock_registry: ClockRegistry = clock_registry or ClockRegistry()
        self._admission: AdmissionLedger = AdmissionLedger()
        self._calibrations_by_node: dict[str, CalibrationLedger] = {}
        self._server: grpc.aio.Server | None = None
        self._health_by_node: dict[str, NodeHealth] = {}
        self._health_lock: LockType = Lock()
        self._connections: dict[str, NodeConnection] = {}
        self._control_generation: int = 0
        self._capture: CaptureStatus = CaptureStatus(
            active=False,
            started_at=None,
            capture_id="",
        )
        self._capture_recording_ids: set[str] = set()
        self._capture_node_ids: set[str] = set()
        self._sample_times_by_node: dict[str, deque[float]] = {}
        self._stream_sample_times: dict[tuple[str, str], deque[float]] = {}
        self._capture_to_send_ms_by_node: dict[str, deque[float]] = {}
        self._capture_to_send_ms_sum_by_node: dict[str, float] = {}
        self._sync_samples_by_node: dict[str, int] = {}
        self._sync_refresh_by_node: dict[str, int] = {}
        self._stale_session_logged: bool = False
        self._streaming_since_monotonic_by_node: dict[str, float] = {}

    @property
    def port(self) -> int:
        """Return the bound listener port.

        Raises:
            RuntimeError: If the server has not started.
        """
        if self._bound_port is None:
            raise RuntimeError("coordinator server is not started")
        return self._bound_port

    @property
    def health(self) -> CoordinatorHealth:
        """Return detached per-node snapshots and coordinator derivation."""
        nodes: dict[str, NodeHealth] = {}
        with self._health_lock:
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
                nodes[node_id] = snapshot
        now: float = time.monotonic()
        for node_id, snapshot in nodes.items():
            if snapshot.state != "streaming":
                continue
            advancement_time: float | None = snapshot.last_sample_monotonic
            if advancement_time is None:
                advancement_time = self._streaming_since_monotonic_by_node.get(node_id)
            if advancement_time is not None and now - advancement_time > STALL_SECONDS:
                snapshot.state = "stalled"
        aggregate_state = "waiting" if not nodes else "capturing" if self._capture.active else "idle"
        return CoordinatorHealth(
            state=aggregate_state,
            session_id=self.session_id,
            capture=self._capture,
            nodes=nodes,
        )

    def camera_for(self, node_id: str) -> CameraMode | str:
        """Return one node's capture source without building a snapshot."""
        with self._health_lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            return "" if health is None else health.camera

    def supports_stream(self, node_id: str, stream_id: str) -> bool:
        """Return whether one node truthfully advertises a stream."""
        with self._health_lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is None:
                return False
            capability: CapabilityStatus | None = health.capabilities.get(stream_id)
            return capability is not None and capability.supported

    def record_association_stats(self, stats: AssociationStats) -> None:
        """Publish detached association verification counters to health."""
        with self._health_lock:
            for health in self._health_by_node.values():
                health.association_matches = stats.matches
                health.association_video_orphans = stats.video_orphans
                health.association_pose_orphans = stats.pose_orphans
                health.association_video_evictions = stats.video_evictions
                health.association_pose_evictions = stats.pose_evictions

    def record_logging_drops(self, dropped_events: int) -> None:
        """Publish the disposable live-logging queue drop count to health."""
        with self._health_lock:
            for health in self._health_by_node.values():
                health.logging_dropped_events = dropped_events

    def record_logging_error(self, message: str) -> None:
        """Surface one recoverable per-event visualization failure."""
        with self._health_lock:
            for health in self._health_by_node.values():
                health.last_error = message
                health.logging_dropped_events += 1

    def _record_transfer_error(self, node_id: str, message: str) -> None:
        """Surface a transfer ownership error on the reporting node."""
        with self._health_lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is not None:
                health.last_error = message

    def _write_sync_report(self, capture: CaptureStatus) -> None:
        """Write one capture report beside every known accepted recording."""
        with self._health_lock:
            sync_by_node: dict[str, SyncStatus] = {
                node_id: health.sync
                for node_id, health in self._health_by_node.items()
                if node_id in self._capture_node_ids
            }
            recording_ids: set[str] = set(self._capture_recording_ids)
            recording_ids.update(
                health.recording.recording_id
                for health in self._health_by_node.values()
                if health.recording.active and health.recording.recording_id
            )
            samples_by_node: dict[str, int] = dict(self._sync_samples_by_node)
        report: SyncReport = build_sync_report(
            capture_id=capture.capture_id,
            session_id=self.session_id,
            written_at=time.time(),
            sync_by_node=sync_by_node,
            samples_by_node=samples_by_node,
        )
        for recording_id in recording_ids:
            write_sync_report(
                self._transfer_root / "accepted" / recording_id / "sync_report.json",
                report,
            )

    async def start(self) -> None:
        """Start accepting gRPC connections.

        Raises:
            RuntimeError: If already started or binding fails.
        """
        if self._server is not None:
            raise RuntimeError("coordinator server is already started")
        server: grpc.aio.Server = grpc.aio.server()
        service_pb2_grpc.add_CoordinatorServiceServicer_to_server(self, server)
        transfer_pb2_grpc.add_TransferServiceServicer_to_server(self.transfer, server)
        bound_port: int = server.add_insecure_port(f"{self._host}:{self._requested_port}")
        if bound_port == 0:
            raise RuntimeError("failed to bind coordinator server")
        await server.start()
        self._server = server
        self._bound_port = bound_port

    async def stop(self) -> None:
        """Stop accepting RPCs and disconnect active streams."""
        if self._capture.active:
            self._write_sync_report(self._capture)
        server: grpc.aio.Server | None = self._server
        self._server = None
        self._bound_port = None
        if server is not None:
            await server.stop(grace=0.0)
        with self._health_lock:
            for health in self._health_by_node.values():
                health.state = "disconnected"

    async def start_capture(self) -> str:
        """Prepare one capture and broadcast START to every connected node.

        Returns:
            Coordinator-generated capture identifier used as every START id.

        Raises:
            RuntimeError: If no node has a live Control stream.
        """
        connections: list[NodeConnection] = list(self._connections.values())
        if not connections:
            raise RuntimeError("no node is connected")
        if self._capture.active:
            for connection in connections:
                self._enqueue_command(
                    control_pb2.COMMAND_TYPE_START,
                    connection,
                    command_id=self._capture.capture_id,
                )
            return self._capture.capture_id
        cameras: list[CameraMode | str] = [
            camera
            for connection in connections
            if (camera := self.camera_for(connection.hello.node_id)) != ""
        ]
        prepared: bool = await asyncio.get_running_loop().run_in_executor(
            None,
            self._on_capture_start,
            cameras,
        )
        if not prepared:
            raise RuntimeError("capture preparation failed; retry START")
        if any(
            self._connections.get(connection.hello.node_id) is not connection
            for connection in connections
        ):
            raise RuntimeError("connection changed while preparing START; retry")
        capture_id: str = uuid4().hex
        self._capture = CaptureStatus(
            active=True,
            started_at=time.time(),
            capture_id=capture_id,
        )
        with self._health_lock:
            self._capture_node_ids = set(self._connections)
            self._capture_recording_ids = {
                health.recording.recording_id
                for health in self._health_by_node.values()
                if health.recording.active and health.recording.recording_id
            }
        for connection in list(self._connections.values()):
            self._enqueue_command(
                control_pb2.COMMAND_TYPE_START,
                connection,
                command_id=capture_id,
            )
        return capture_id

    async def stop_capture(self) -> str:
        """Broadcast STOP and clear the session capture boundary.

        Returns:
            Unique command identifier.

        Raises:
            RuntimeError: If no node has a live Control stream.
        """
        if not self._capture.active:
            raise RuntimeError("capture is not active")
        stopped_capture: CaptureStatus = self._capture
        command_id: str = uuid4().hex
        for connection in list(self._connections.values()):
            self._enqueue_command(
                control_pb2.COMMAND_TYPE_STOP,
                connection,
                command_id=command_id,
            )
        self._capture = CaptureStatus(
            active=False,
            started_at=None,
            capture_id=stopped_capture.capture_id,
        )
        self._write_sync_report(stopped_capture)
        return command_id

    async def request_configuration(self, streams: dict[str, bool]) -> str:
        """Request a complete stream configuration from the connected node.

        Args:
            streams: Stream identifiers mapped to requested enabled states.

        Returns:
            Unique configuration command identifier.

        Raises:
            RuntimeError: If no node has a live Control stream.
        """
        connections: list[NodeConnection] = list(self._connections.values())
        if not connections:
            raise RuntimeError("no node is connected")
        command_id: str = uuid4().hex
        configure: control_pb2.Configure = control_pb2.Configure(
            command_id=command_id,
            request=capability_pb2.ConfigurationRequest(
                streams=[
                    capability_pb2.StreamConfigRequest(stream_id=stream_id, enabled=enabled)
                    for stream_id, enabled in sorted(streams.items())
                ]
            ),
        )
        for connection in connections:
            connection.pending_configurations.add(command_id)
            connection.queue.put_nowait(
                control_pb2.CoordinatorMessage(configure=configure)
            )
        return command_id

    async def send_time_ping(self, node_id: str | None = None) -> str:
        """Queue one NTP-style time ping for one connected node.

        Returns:
            Unique ping identifier echoed by the node.

        Raises:
            RuntimeError: If no node has a live Control stream.
        """
        if node_id is None:
            if len(self._connections) != 1:
                raise RuntimeError("node_id is required unless exactly one node is connected")
            connection: NodeConnection | None = next(iter(self._connections.values()))
        else:
            connection = self._connections.get(node_id)
        if connection is None:
            raise RuntimeError("no node is connected")
        refresh_id: int = self._sync_refresh_by_node.get(connection.hello.node_id, 0) + 1
        self._sync_refresh_by_node[connection.hello.node_id] = refresh_id
        return self._enqueue_time_ping(connection, refresh_id)

    @staticmethod
    def _enqueue_command(
        command_type: int,
        connection: NodeConnection,
        *,
        command_id: str | None = None,
    ) -> str:
        """Put one command on a specific Control connection's queue."""
        resolved_command_id: str = command_id or uuid4().hex
        command: control_pb2.Command = control_pb2.Command(
            command_id=resolved_command_id,
            type=command_type,
        )
        connection.pending_commands.add(resolved_command_id)
        connection.queue.put_nowait(control_pb2.CoordinatorMessage(command=command))
        return resolved_command_id

    async def Control(
        self,
        request_iterator: AsyncIterator[control_pb2.NodeMessage],
        context: Any,
    ) -> AsyncIterator[control_pb2.CoordinatorMessage]:
        """Handshake and operate one node Control stream."""
        try:
            first_message: control_pb2.NodeMessage = await anext(request_iterator)
        except StopAsyncIteration:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "first Control message must be NodeHello")
            return
        if first_message.WhichOneof("msg") != "hello":
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "first Control message must be NodeHello")
            return
        hello: control_pb2.NodeHello = first_message.hello
        if hello.protocol_version != control_pb2.PROTOCOL_VERSION_6:
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"node protocol version {hello.protocol_version}; coordinator protocol version {control_pb2.PROTOCOL_VERSION_6}",
            )
            return

        node_id: str = hello.node_id
        connection_token: str = uuid4().hex
        self._control_generation += 1
        connection: NodeConnection = NodeConnection(
            token=connection_token,
            queue=asyncio.Queue(),
            peer=context.peer(),
            hello=hello,
            generation=self._control_generation,
        )
        self._connections[node_id] = connection
        self.clock_registry.clear_node(node_id)
        self._admission.reset_node_timestamps(node_id)
        camera: CameraMode | str = camera_mode_from_wire(hello.camera)
        with self._health_lock:
            calibrations: CalibrationLedger = CalibrationLedger(session_id=self.session_id)
            calibrations.reset(node_id, self.session_id)
            self._calibrations_by_node[node_id] = calibrations
            self._health_by_node[node_id] = NodeHealth(
                state="connected",
                session_id=self.session_id,
                node_id=node_id,
                model=hello.model,
                camera=camera,
                capabilities=capabilities_from_proto(hello.capabilities.streams),
                recording=recording_from_proto(hello.recording),
            )
            if (
                self._capture.active
                and hello.recording.active
                and hello.recording.recording_id
            ):
                self._capture_recording_ids.add(hello.recording.recording_id)
            if self._capture.active:
                self._capture_node_ids.add(node_id)
        self._sample_times_by_node[node_id] = deque(maxlen=ROLLING_SAMPLE_COUNT)
        self._capture_to_send_ms_by_node[node_id] = deque(maxlen=ROLLING_SAMPLE_COUNT)
        self._capture_to_send_ms_sum_by_node[node_id] = 0.0
        self._streaming_since_monotonic_by_node.pop(node_id, None)

        consumer_task: asyncio.Task[None] = asyncio.create_task(
            self._consume_control(
                request_iterator,
                node_id,
                connection,
            )
        )
        try:
            yield control_pb2.CoordinatorMessage(
                welcome=control_pb2.Welcome(
                    protocol_version=control_pb2.PROTOCOL_VERSION_6,
                    session_id=self.session_id,
                )
            )
            if self._connections.get(node_id) is not connection:
                return
            if self._capture.active:
                if self._capture.capture_id not in connection.pending_commands:
                    self._enqueue_command(
                        control_pb2.COMMAND_TYPE_START,
                        connection,
                        command_id=self._capture.capture_id,
                    )
            elif self.auto_start:
                try:
                    await self.start_capture()
                except RuntimeError:
                    return
            connection.sync_task = asyncio.create_task(
                self._run_time_sync(node_id, connection)
            )
            while True:
                if self._connections.get(node_id) is not connection:
                    return
                if consumer_task.done() and connection.queue.empty():
                    await consumer_task
                    return
                try:
                    response: control_pb2.CoordinatorMessage = await asyncio.wait_for(
                        connection.queue.get(),
                        timeout=0.1,
                    )
                except TimeoutError:
                    continue
                if self._connections.get(node_id) is not connection:
                    return
                yield response
        finally:
            consumer_task.cancel()
            tasks: list[asyncio.Task[None]] = [consumer_task]
            if connection.sync_task is not None:
                connection.sync_task.cancel()
                tasks.append(connection.sync_task)
            await asyncio.gather(*tasks, return_exceptions=True)
            if self._connections.get(node_id) is connection:
                self._connections.pop(node_id, None)
                recording_id: str = hello.recording.recording_id
                with self._health_lock:
                    health: NodeHealth | None = self._health_by_node.get(node_id)
                    if health is not None:
                        health.state = "disconnected"
                        recording_id = health.recording.recording_id or recording_id
                self._persist_live_observations(recording_id)

    async def _consume_control(
        self,
        request_iterator: AsyncIterator[control_pb2.NodeMessage],
        node_id: str,
        connection: NodeConnection,
    ) -> None:
        """Consume acknowledgements and status updates for one Control RPC."""
        async for message in request_iterator:
            coordinator_receive_ns: int = time.monotonic_ns()
            if self._connections.get(node_id) is not connection:
                return
            message_type: str | None = message.WhichOneof("msg")
            if message_type == "ack":
                ack: control_pb2.CommandAck = message.ack
                if ack.command_id in connection.pending_commands:
                    connection.pending_commands.discard(ack.command_id)
                    with self._health_lock:
                        health: NodeHealth | None = self._health_by_node.get(node_id)
                        if health is not None:
                            health.last_ack_state = ack.applied_state
                            health.last_error = ack.error
            elif message_type == "status":
                self._apply_status(node_id, message.status)
            elif message_type == "configure_ack":
                configure_ack: control_pb2.ConfigureAck = message.configure_ack
                if configure_ack.command_id in connection.pending_configurations:
                    connection.pending_configurations.discard(configure_ack.command_id)
                    self._apply_configuration(node_id, configure_ack.applied)
            elif message_type == "calibration":
                self._apply_calibration(node_id, message.calibration)
            elif message_type == "time_pong":
                self._on_time_sync_pong(
                    node_id,
                    connection,
                    message.time_pong,
                    coordinator_receive_ns,
                )

    async def _run_time_sync(
        self,
        node_id: str,
        connection: NodeConnection,
    ) -> None:
        """Send the initial probe burst and periodic refreshes while connected."""
        refresh_id: int = self._sync_refresh_by_node.get(node_id, 0)
        self._sync_refresh_by_node[node_id] = refresh_id
        for probe_index in range(TIME_SYNC_BURST_COUNT):
            if self._connections.get(node_id) is not connection:
                return
            self._enqueue_time_ping(connection, refresh_id)
            if probe_index + 1 < TIME_SYNC_BURST_COUNT:
                await asyncio.sleep(TIME_SYNC_BURST_INTERVAL_SECONDS)
        while self._connections.get(node_id) is connection:
            await asyncio.sleep(TIME_SYNC_REFRESH_SECONDS)
            if self._connections.get(node_id) is not connection:
                return
            refresh_id = self._sync_refresh_by_node.get(node_id, refresh_id) + 1
            self._sync_refresh_by_node[node_id] = refresh_id
            self._enqueue_time_ping(connection, refresh_id)

    @staticmethod
    def _enqueue_time_ping(connection: NodeConnection, refresh_id: int) -> str:
        """Queue one timestamped ping and retain its immutable send metadata."""
        ping_id: str = uuid4().hex
        coordinator_send_ns: int = time.monotonic_ns()
        if len(connection.pending_time_pings) >= 64:
            oldest_ping_id: str = next(iter(connection.pending_time_pings))
            connection.pending_time_pings.pop(oldest_ping_id)
        connection.pending_time_pings[ping_id] = (refresh_id, coordinator_send_ns)
        connection.queue.put_nowait(
            control_pb2.CoordinatorMessage(
                time_ping=control_pb2.TimePing(
                    ping_id=ping_id,
                    coordinator_send_ns=coordinator_send_ns,
                )
            )
        )
        return ping_id

    def _on_time_sync_pong(
        self,
        node_id: str,
        connection: NodeConnection,
        pong: control_pb2.TimePong,
        coordinator_receive_ns: int,
    ) -> None:
        """Validate one pong, update health, and publish the viewer mapping."""
        pending: tuple[int, int] | None = connection.pending_time_pings.pop(
            pong.ping_id,
            None,
        )
        if pending is None:
            return
        refresh_id: int = pending[0]
        coordinator_send_ns: int = pending[1]
        if pong.coordinator_send_ns != coordinator_send_ns:
            with self._health_lock:
                health: NodeHealth | None = self._health_by_node.get(node_id)
                if health is not None:
                    health.last_error = "time-sync pong send timestamp does not match ping"
            return
        try:
            estimate: TimeSyncEstimate = connection.time_sync.observe(
                coordinator_send_ns,
                pong.node_receive_ns,
                pong.node_send_ns,
                coordinator_receive_ns,
                refresh_id=refresh_id,
            )
        except ValueError as error:
            with self._health_lock:
                health = self._health_by_node.get(node_id)
                if health is not None:
                    health.last_error = str(error)
            return
        sync: SyncStatus = SyncStatus(
            offset_ns=estimate.offset_ns,
            uncertainty_ns=estimate.uncertainty_ns,
            drift_ppm=estimate.drift_ppm,
            rtt_min_ms=estimate.rtt_min_ms,
            synchronized=estimate.synchronized,
        )
        with self._health_lock:
            health = self._health_by_node.get(node_id)
            if health is not None:
                health.sync = sync
            self._sync_samples_by_node[node_id] = estimate.samples
        self.clock_registry.set_sync(
            node_id,
            estimate.offset_ns,
            estimate.uncertainty_ns,
        )

    def _apply_calibration(
        self,
        node_id: str,
        report: calibration_pb2.CalibrationReport,
    ) -> None:
        """Validate and publish one epoch-scoped camera-rig report."""
        with self._health_lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            calibrations: CalibrationLedger | None = self._calibrations_by_node.get(node_id)
            if health is None or calibrations is None:
                return
            supported_streams: frozenset[str] = frozenset(
                stream_id
                for stream_id, capability in health.capabilities.items()
                if capability.supported
            )
            allowed_streams: frozenset[str] = allowed_calibration_streams(
                health.camera,
                supported_streams,
            )
            admission: CalibrationAdmission = calibrations.accept(
                report,
                allowed_streams,
            )
            health.observed_drops += admission.rejected_count
            if admission.rejection_reasons:
                health.last_error = admission.rejection_reasons[-1]
        for event in admission.events:
            self._on_calibration(event)

    def _apply_configuration(
        self,
        node_id: str,
        applied: capability_pb2.AppliedConfiguration,
    ) -> None:
        """Store one complete token-gated applied configuration."""
        with self._health_lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            if health is not None:
                health.applied_configuration = self._validated_applied_configuration(
                    node_id,
                    applied.streams,
                )

    def _validated_applied_configuration(
        self,
        node_id: str,
        streams: Iterable[capability_pb2.AppliedStreamConfig],
    ) -> dict[str, AppliedStreamStatus]:
        """Validate node-reported applied state against advertised capability."""
        health: NodeHealth | None = self._health_by_node.get(node_id)
        if health is None:
            return {}
        validated: dict[str, AppliedStreamStatus] = {}
        for stream in streams:
            capability: CapabilityStatus | None = health.capabilities.get(
                stream.stream_id
            )
            if capability is None:
                continue
            validated[stream.stream_id] = AppliedStreamStatus(
                enabled=stream.enabled and capability.supported,
                supported=capability.supported,
                detail=capability.detail or stream.detail,
            )
        return validated

    def _apply_status(self, node_id: str, status: control_pb2.NodeStatus) -> None:
        """Apply one node-owned health update.

        Stream telemetry augments the legacy aggregate fields.
        """
        state_names: dict[int, HealthState] = {
            control_pb2.NODE_STATE_READY: "ready",
            control_pb2.NODE_STATE_STREAMING: "streaming",
            control_pb2.NODE_STATE_ERROR: "error",
        }
        recording_to_persist: str = ""
        with self._health_lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            calibrations: CalibrationLedger | None = self._calibrations_by_node.get(node_id)
            if health is None or calibrations is None:
                return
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
            health.thermal_state = THERMAL_STATE_NAMES.get(
                status.thermal_state,
                "unspecified",
            )
            health.battery_level = status.battery_level
            health.recording = updated_recording
            if (
                self._capture.active
                and updated_recording.active
                and updated_recording.recording_id
            ):
                self._capture_recording_ids.add(updated_recording.recording_id)
            health.applied_configuration = self._validated_applied_configuration(
                node_id,
                status.applied_configuration.streams
            )
            for stream_health in health.streams.values():
                stream_health.local_drops = 0
                stream_health.queue_depth = 0
                stream_health.reported_rate_hz = 0.0
            telemetry: capability_pb2.StreamTelemetry
            for telemetry in status.streams:
                capability: CapabilityStatus | None = health.capabilities.get(
                    telemetry.stream_id
                )
                if capability is None or not capability.supported:
                    continue
                stream_health: StreamHealth = health.streams.setdefault(
                    telemetry.stream_id,
                    StreamHealth(),
                )
                stream_health.local_drops = telemetry.local_drops
                stream_health.queue_depth = telemetry.queue_depth
                stream_health.reported_rate_hz = telemetry.rate_hz
            if health.state == "streaming" and previous_state != "streaming":
                self._streaming_since_monotonic_by_node[node_id] = time.monotonic()
            elif health.state != "streaming":
                self._streaming_since_monotonic_by_node.pop(node_id, None)
        if recording_to_persist:
            self._persist_live_observations(recording_to_persist)

    async def StreamVideo(
        self,
        request_iterator: AsyncIterator[video_pb2.VideoSample],
        context: Any,
    ) -> video_pb2.VideoStreamSummary:
        """Accept one ordered client-streaming video RPC."""
        return await self._consume_stream(
            request_iterator, context, stream_name="video",
            from_proto=VideoSampleEvent.from_proto,
            on_event=self._on_sample,
            summary_factory=lambda count: video_pb2.VideoStreamSummary(received_count=count),
            keyframe=lambda sample: sample.keyframe,
            capture_to_send_ns=lambda sample: sample.send_timestamp_ns - sample.identity.source_timestamp_ns,
        )

    async def StreamPoses(
        self,
        request_iterator: AsyncIterator[pose_pb2.PoseSample],
        context: Any,
    ) -> pose_pb2.PoseStreamSummary:
        """Accept one ordered client-streaming full-pose or attitude RPC."""
        return await self._consume_stream(
            request_iterator, context, stream_name="pose",
            from_proto=pose_event_from_proto,
            on_event=self._on_pose,
            summary_factory=lambda count: pose_pb2.PoseStreamSummary(received_count=count),
            validate=validate_pose_sample,
        )

    async def StreamImu(
        self,
        request_iterator: AsyncIterator[imu_pb2.ImuSample],
        context: Any,
    ) -> imu_pb2.ImuStreamSummary:
        """Accept one ordered client-streaming raw IMU RPC."""
        return await self._consume_stream(
            request_iterator, context, stream_name="imu",
            from_proto=ImuSampleEvent.from_proto,
            on_event=self._on_imu,
            summary_factory=lambda count: imu_pb2.ImuStreamSummary(received_count=count),
        )

    async def StreamDepth(
        self,
        request_iterator: AsyncIterator[depth_pb2.DepthSample],
        context: Any,
    ) -> depth_pb2.DepthStreamSummary:
        """Accept one ordered client-streaming uint16 millimeter depth RPC."""
        return await self._consume_stream(
            request_iterator, context, stream_name="depth",
            from_proto=DepthSampleEvent.from_proto,
            on_event=self._on_depth,
            summary_factory=lambda count: depth_pb2.DepthStreamSummary(received_count=count),
            validate=validate_depth_sample,
            should_emit=lambda identity: self.supports_stream(
                identity.node_id,
                identity.stream_id,
            ),
        )

    async def StreamConfidence(
        self,
        request_iterator: AsyncIterator[depth_pb2.ConfidenceSample],
        context: Any,
    ) -> depth_pb2.ConfidenceStreamSummary:
        """Accept one ordered client-streaming ARKit confidence RPC."""
        return await self._consume_stream(
            request_iterator, context, stream_name="confidence",
            from_proto=ConfidenceSampleEvent.from_proto,
            on_event=self._on_confidence,
            summary_factory=lambda count: depth_pb2.ConfidenceStreamSummary(received_count=count),
            validate=lambda sample: (
                None
                if validate_image_layout(
                    sample.width, sample.height, sample.row_stride_bytes, 1, sample.data
                )
                else "invalid confidence image layout"
            ),
            should_emit=lambda identity: self.supports_stream(
                identity.node_id,
                identity.stream_id,
            ),
        )

    async def _consume_stream(
        self,
        request_iterator: AsyncIterator[SampleT],
        context: Any,
        *,
        stream_name: StreamName,
        from_proto: Callable[..., EventT],
        on_event: Callable[[EventT], None],
        summary_factory: Callable[[int], SummaryT],
        validate: Callable[[SampleT], str | None] | None = None,
        should_emit: Callable[[common_pb2.SampleIdentity], bool] | None = None,
        keyframe: Callable[[SampleT], bool] | None = None,
        capture_to_send_ns: Callable[[SampleT], int] | None = None,
    ) -> SummaryT:
        """Consume one fenced, ordered sensor stream through shared admission."""
        received_count: int = 0
        peer_connections: dict[str, NodeConnection] = {
            node_id: connection
            for node_id, connection in self._connections.items()
            if connection.peer == context.peer()
        }
        try:
            first_sample: SampleT = await anext(request_iterator)
        except StopAsyncIteration:
            return summary_factory(received_count)
        fence: ControlFence = await self._require_active_peer(
            context,
            stream_name,
            first_sample.identity.node_id,
            peer_connections.get(first_sample.identity.node_id),
        )

        async def samples() -> AsyncIterator[SampleT]:
            """Restore the first sample consumed to resolve node ownership."""
            yield first_sample
            async for remaining_sample in request_iterator:
                yield remaining_sample

        async for sample in samples():
            if validate is not None:
                rejection_reason: str | None = validate(sample)
                if rejection_reason is not None:
                    await context.abort(grpc.StatusCode.INVALID_ARGUMENT, rejection_reason)
            identity: common_pb2.SampleIdentity = sample.identity
            admission: Admission | None = await self._accept_identity(
                identity, context, stream_name, fence
            )
            if admission is None:
                continue
            event: EventT = from_proto(
                sample,
                receive_monotonic=admission.receive_monotonic,
                admission_camera=admission.camera,
                control_generation=admission.control_generation,
            )
            if should_emit is None or should_emit(identity):
                on_event(event)
            received_count += 1
            self._record_accepted_sample(
                identity=identity,
                receive_monotonic=admission.receive_monotonic,
                gap=admission.gap,
                keyframe=False if keyframe is None else keyframe(sample),
                capture_to_send_ns=(
                    None if capture_to_send_ns is None else capture_to_send_ns(sample)
                ),
            )
        return summary_factory(received_count)

    async def _require_active_peer(
        self,
        context: Any,
        stream_name: str,
        node_id: str,
        connection: NodeConnection | None,
    ) -> ControlFence:
        """Capture the Control owner of a data RPC sharing its transport peer."""
        if connection is None:
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"{stream_name} RPC must share the active Control connection",
            )
        assert connection is not None
        return ControlFence(
            connection_token=connection.token,
            generation=connection.generation,
            camera=self.camera_for(node_id),
            node_id=node_id,
        )

    async def _accept_identity(
        self,
        identity: common_pb2.SampleIdentity,
        context: Any,
        stream_name: StreamName,
        fence: ControlFence,
    ) -> Admission | None:
        """Apply generation, mode, capability, identity, and ordering rules."""
        connection: NodeConnection | None = self._connections.get(fence.node_id)
        if connection is None or (
            context.peer() != connection.peer
            or connection.token != fence.connection_token
            or connection.generation != fence.generation
        ):
            result: Admission | Rejection = Rejection(
                kind="superseded",
                reason=f"{stream_name} RPC belongs to a superseded Control generation",
            )
        else:
            with self._health_lock:
                health: NodeHealth | None = self._health_by_node.get(fence.node_id)
            if health is None:
                await context.abort(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    f"{stream_name} RPC has no active node health",
                )
                return None
            active_node_id: str = health.node_id
            recording_id: str = health.recording.recording_id
            capability: CapabilityStatus | None = health.capabilities.get(
                identity.stream_id
            )
            capability_supported: bool = (
                capability is not None and capability.supported
            )
            result = self._admission.admit(
                identity,
                fence,
                stream_name=stream_name,
                active_node_id=active_node_id,
                session_id=self.session_id,
                recording_id=recording_id,
                capability_supported=capability_supported,
            )
        if isinstance(result, Admission):
            return result
        if result.fatal:
            status_code: grpc.StatusCode = (
                grpc.StatusCode.FAILED_PRECONDITION
                if result.kind == "superseded"
                else grpc.StatusCode.INVALID_ARGUMENT
            )
            await context.abort(status_code, result.reason)
        with self._health_lock:
            health = self._health_by_node.get(fence.node_id)
            if health is None:
                return None
            health.observed_drops += 1
            if result.kind == "unsupported":
                expected_health: StreamHealth | None = health.streams.get(
                    identity.stream_id
                )
                if expected_health is not None:
                    expected_health.observed_drops += 1
            else:
                self._stream_health(health, identity).observed_drops += 1
        if result.kind == "stale_session" and not self._stale_session_logged:
            self._stale_session_logged = True
            print(
                f"warning: dropping stale-session samples ({identity.session_id!r}; current {self.session_id!r})",
                flush=True,
            )
        return None

    def _persist_live_observations(self, recording_id: str = "") -> None:
        """Persist this coordinator session's accepted live identities."""
        if not recording_id:
            return
        sidecar_path: Path = self._observation_root / f"{self.session_id}-{recording_id}.json"
        identities: set[ObservedIdentity] = self._admission.observations(recording_id)
        existing: LiveObservationSidecar | None = read_live_observations(sidecar_path)
        if existing is not None and existing.recording_id == recording_id:
            identities.update(existing.identities)
        sidecar: LiveObservationSidecar = LiveObservationSidecar(
            session_id=self.session_id,
            recording_id=recording_id,
            identities=sorted(identities),
        )
        write_live_observations(sidecar_path, sidecar)
        # Persisted identities are never re-read in this process; dropping
        # them bounds memory across long-lived multi-recording coordinators.
        self._admission.discard_observations(recording_id)

    def _record_accepted_sample(
        self,
        identity: common_pb2.SampleIdentity,
        receive_monotonic: float,
        gap: int,
        keyframe: bool = False,
        capture_to_send_ns: int | None = None,
    ) -> None:
        """Update per-stream health and video-only flat health fields."""
        node_id: str = identity.node_id
        is_video: bool = identity.stream_id.startswith("video/")
        sample_times: deque[float] = self._sample_times_by_node.setdefault(
            node_id,
            deque(maxlen=ROLLING_SAMPLE_COUNT),
        )
        if is_video:
            sample_times.append(receive_monotonic)
        stream_key: tuple[str, str] = (identity.node_id, identity.stream_id)
        stream_times: deque[float] = self._stream_sample_times.setdefault(
            stream_key,
            deque(maxlen=ROLLING_SAMPLE_COUNT),
        )
        stream_times.append(receive_monotonic)
        rate_hz: float = _rolling_rate(sample_times)
        stream_rate_hz: float = _rolling_rate(stream_times)
        capture_to_send_times: deque[float] = self._capture_to_send_ms_by_node.setdefault(
            node_id,
            deque(maxlen=ROLLING_SAMPLE_COUNT),
        )
        if is_video and capture_to_send_ns is not None:
            capture_to_send_ms: float = capture_to_send_ns / 1_000_000.0
            capture_sum: float = self._capture_to_send_ms_sum_by_node.get(node_id, 0.0)
            if len(capture_to_send_times) == ROLLING_SAMPLE_COUNT:
                capture_sum -= capture_to_send_times[0]
            capture_to_send_times.append(capture_to_send_ms)
            capture_sum += capture_to_send_ms
            self._capture_to_send_ms_sum_by_node[node_id] = capture_sum
        with self._health_lock:
            health: NodeHealth | None = self._health_by_node.get(node_id)
            calibrations: CalibrationLedger | None = self._calibrations_by_node.get(node_id)
            if health is None:
                return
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
                    calibrations.observe_epoch(
                        self.session_id,
                        identity.stream_epoch,
                    )
                health.stream_epoch = identity.stream_epoch
                health.last_sequence = identity.sequence
                health.sample_count += 1
                health.keyframe_count += int(keyframe)
                health.last_sample_monotonic = receive_monotonic
                health.approx_rate_hz = rate_hz
                if capture_to_send_ns is not None:
                    health.last_capture_to_send_ns = capture_to_send_ns
                    health.capture_to_send_ms_mean = (
                        self._capture_to_send_ms_sum_by_node[node_id]
                        / len(capture_to_send_times)
                    )
                    health.capture_to_send_ms_max = max(capture_to_send_times)

    def _stream_health(
        self,
        health: NodeHealth,
        identity: common_pb2.SampleIdentity,
    ) -> StreamHealth:
        """Return mutable health for an identity while the health lock is held."""
        return health.streams.setdefault(identity.stream_id, StreamHealth())
