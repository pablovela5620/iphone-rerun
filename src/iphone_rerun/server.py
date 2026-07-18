"""Async gRPC coordinator for the V6 sensor protocol."""

import asyncio
import time
from _thread import LockType
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import replace
from pathlib import Path
from threading import Lock
from typing import Any, Final, Protocol, TypeVar
from uuid import uuid4

import grpc

from iphone_rerun.association import AssociationStats
from iphone_rerun.admission import (
    Admission,
    AdmissionLedger,
    ControlFence,
    Rejection,
    StreamName,
    allowed_calibration_streams,
    camera_mode_from_wire,
)
from iphone_rerun.node_health import (
    CalibrationAdmission,
    CalibrationLedger,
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
from iphone_rerun.status import AppliedStreamStatus, CapabilityStatus, RecordingStatus, ThermalStatus
from iphone_rerun.streams import (
    CameraMode,
)
from iphone_rerun.transfer_server import TransferServicer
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
        on_capture_start: Callable[[str], bool] | None = None,
        auto_start: bool = False,
        transfer_root: Path = Path("coordinator-recordings"),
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
            on_capture_start: Synchronous callback receiving the current camera
                mode immediately before each START.
            auto_start: Whether a valid hello is immediately followed by START.
            transfer_root: Durable staging and accepted-segment root.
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
        self._on_capture_start: Callable[[str], bool] = on_capture_start or (
            lambda _camera: True
        )
        self.auto_start: bool = auto_start
        self.transfer: TransferServicer = TransferServicer(transfer_root)
        self._observation_root: Path = transfer_root / "observations"
        self.session_id: str = uuid4().hex
        self._admission: AdmissionLedger = AdmissionLedger()
        self._calibrations: CalibrationLedger = CalibrationLedger(
            session_id=self.session_id
        )
        self._server: grpc.aio.Server | None = None
        self._health: NodeHealth = NodeHealth(session_id=self.session_id)
        self._health_lock: LockType = Lock()
        self._command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] | None = None
        self._connection_token: str | None = None
        self._control_generation: int = 0
        self._control_peer: str | None = None
        self._pending_commands: dict[str, set[str]] = {}
        self._pending_configurations: dict[str, set[str]] = {}
        self._time_pongs: deque[tuple[str, int, int, int, int]] = deque(maxlen=256)
        self._sample_times: deque[float] = deque(maxlen=ROLLING_SAMPLE_COUNT)
        self._stream_sample_times: dict[tuple[str, str], deque[float]] = {}
        self._capture_to_send_ms: deque[float] = deque(maxlen=ROLLING_SAMPLE_COUNT)
        self._capture_to_send_ms_sum: float = 0.0
        self._stale_session_logged: bool = False
        self._streaming_since_monotonic: float | None = None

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
    def health(self) -> NodeHealth:
        """Return a detached, derived health snapshot."""
        with self._health_lock:
            snapshot: NodeHealth = replace(self._health)
            snapshot.streams = {
                stream_id: replace(stream_health)
                for stream_id, stream_health in self._health.streams.items()
            }
            snapshot.capabilities = dict(self._health.capabilities)
            snapshot.calibrations = dict(self._calibrations.calibrations)
            snapshot.applied_configuration = dict(self._health.applied_configuration)
        if snapshot.state == "streaming":
            advancement_time: float | None = snapshot.last_sample_monotonic
            if advancement_time is None:
                advancement_time = self._streaming_since_monotonic
            if (
                advancement_time is not None
                and time.monotonic() - advancement_time > STALL_SECONDS
            ):
                snapshot.state = "stalled"
        return snapshot

    @property
    def camera(self) -> CameraMode | str:
        """Return the current capture source without building a snapshot."""
        with self._health_lock:
            return self._health.camera

    def supports_stream(self, stream_id: str) -> bool:
        """Return whether the current node truthfully advertises a stream."""
        with self._health_lock:
            capability: CapabilityStatus | None = self._health.capabilities.get(stream_id)
            return capability is not None and capability.supported

    def record_association_stats(self, stats: AssociationStats) -> None:
        """Publish detached association verification counters to health."""
        with self._health_lock:
            self._health.association_matches = stats.matches
            self._health.association_video_orphans = stats.video_orphans
            self._health.association_pose_orphans = stats.pose_orphans
            self._health.association_video_evictions = stats.video_evictions
            self._health.association_pose_evictions = stats.pose_evictions

    def record_logging_drops(self, dropped_events: int) -> None:
        """Publish the disposable live-logging queue drop count to health."""
        with self._health_lock:
            self._health.logging_dropped_events = dropped_events

    def record_logging_error(self, message: str) -> None:
        """Surface one recoverable per-event visualization failure."""
        with self._health_lock:
            self._health.last_error = message
            self._health.logging_dropped_events += 1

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
        server: grpc.aio.Server | None = self._server
        self._server = None
        self._bound_port = None
        if server is not None:
            await server.stop(grace=0.0)
        with self._health_lock:
            self._health.state = "disconnected"

    async def start_capture(self) -> str:
        """Send an idempotent START command to the connected node.

        Returns:
            Unique command identifier.

        Raises:
            RuntimeError: If no node has a live Control stream.
        """
        return await self._send_command(control_pb2.COMMAND_TYPE_START)

    async def stop_capture(self) -> str:
        """Send an idempotent STOP command to the connected node.

        Returns:
            Unique command identifier.

        Raises:
            RuntimeError: If no node has a live Control stream.
        """
        return await self._send_command(control_pb2.COMMAND_TYPE_STOP)

    async def request_configuration(self, streams: dict[str, bool]) -> str:
        """Request a complete stream configuration from the connected node.

        Args:
            streams: Stream identifiers mapped to requested enabled states.

        Returns:
            Unique configuration command identifier.

        Raises:
            RuntimeError: If no node has a live Control stream.
        """
        command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] | None = self._command_queue
        connection_token: str | None = self._connection_token
        if command_queue is None or connection_token is None:
            raise RuntimeError("no node is connected")
        pending: set[str] | None = self._pending_configurations.get(connection_token)
        if pending is None:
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
        pending.add(command_id)
        command_queue.put_nowait(control_pb2.CoordinatorMessage(configure=configure))
        return command_id

    async def send_time_ping(self) -> str:
        """Queue one NTP-style time ping for the connected node.

        Returns:
            Unique ping identifier echoed by the node.

        Raises:
            RuntimeError: If no node has a live Control stream.
        """
        command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] | None = self._command_queue
        if command_queue is None or self._connection_token is None:
            raise RuntimeError("no node is connected")
        ping_id: str = uuid4().hex
        coordinator_send_ns: int = time.monotonic_ns()
        command_queue.put_nowait(control_pb2.CoordinatorMessage(
            time_ping=control_pb2.TimePing(
                ping_id=ping_id,
                coordinator_send_ns=coordinator_send_ns,
            )
        ))
        return ping_id

    async def _send_command(self, command_type: int) -> str:
        """Queue a command for the current Control RPC.

        Args:
            command_type: START or STOP enum value.

        Returns:
            Generated command identifier.

        Raises:
            RuntimeError: If no node is connected.
        """
        command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] | None = self._command_queue
        connection_token: str | None = self._connection_token
        if command_queue is None or connection_token is None:
            raise RuntimeError("no node is connected")
        pending_commands: set[str] | None = self._pending_commands.get(connection_token)
        if pending_commands is None:
            raise RuntimeError("no node is connected")
        if command_type == control_pb2.COMMAND_TYPE_START:
            command_id: str | None = await self._prepare_and_enqueue_start(
                connection_token,
                command_queue,
                pending_commands,
            )
            if command_id is not None:
                return command_id
            if (
                self._connection_token != connection_token
                or self._command_queue is not command_queue
                or self._pending_commands.get(connection_token) is not pending_commands
            ):
                raise RuntimeError("connection changed while preparing START; retry")
            raise RuntimeError("capture preparation failed; retry START")
        return self._enqueue_command(command_type, command_queue, pending_commands)

    async def _prepare_and_enqueue_start(
        self,
        connection_token: str,
        command_queue: asyncio.Queue[control_pb2.CoordinatorMessage],
        pending_commands: set[str],
    ) -> str | None:
        """Prepare capture and enqueue START if Control ownership is unchanged."""
        camera_mode: CameraMode | str = self.camera
        prepared: bool = await asyncio.get_running_loop().run_in_executor(
            None,
            self._on_capture_start,
            camera_mode,
        )
        if (
            not prepared
            or self._connection_token != connection_token
            or self._command_queue is not command_queue
            or self._pending_commands.get(connection_token) is not pending_commands
        ):
            return None
        return self._enqueue_command(
            control_pb2.COMMAND_TYPE_START,
            command_queue,
            pending_commands,
        )

    @staticmethod
    def _enqueue_command(
        command_type: int,
        command_queue: asyncio.Queue[control_pb2.CoordinatorMessage],
        pending_commands: set[str],
    ) -> str:
        """Put one command on a specific Control connection's queue."""
        command_id: str = uuid4().hex
        command: control_pb2.Command = control_pb2.Command(
            command_id=command_id,
            type=command_type,
        )
        pending_commands.add(command_id)
        command_queue.put_nowait(control_pb2.CoordinatorMessage(command=command))
        return command_id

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

        connection_token: str = uuid4().hex
        self._control_generation += 1
        command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] = asyncio.Queue()
        pending_commands: set[str] = set()
        pending_configurations: set[str] = set()
        self._connection_token = connection_token
        self._control_peer = context.peer()
        self._command_queue = command_queue
        self._pending_commands[connection_token] = pending_commands
        self._pending_configurations[connection_token] = pending_configurations
        self._time_pongs = deque(maxlen=256)
        self._admission.reset_node_timestamps(hello.node_id)
        camera: CameraMode | str = camera_mode_from_wire(hello.camera)
        with self._health_lock:
            self._calibrations.reset(hello.node_id, self.session_id)
            self._health.state = "connected"
            self._health.node_id = hello.node_id
            self._health.model = hello.model
            self._health.camera = camera
            self._health.stream_epoch = 0
            self._health.last_sequence = 0
            self._health.sample_count = 0
            self._health.keyframe_count = 0
            self._health.last_sample_monotonic = None
            self._health.approx_rate_hz = 0.0
            self._health.local_drops = 0
            self._health.last_capture_to_send_ns = 0
            self._health.streams = {}
            self._health.applied_configuration = {}
            self._health.capabilities = capabilities_from_proto(
                hello.capabilities.streams
            )
            self._health.last_error = ""
            self._health.recording = recording_from_proto(hello.recording)

        consumer_task: asyncio.Task[None] = asyncio.create_task(
            self._consume_control(
                request_iterator,
                connection_token,
                pending_commands,
                pending_configurations,
            )
        )
        try:
            yield control_pb2.CoordinatorMessage(
                welcome=control_pb2.Welcome(
                    protocol_version=control_pb2.PROTOCOL_VERSION_6,
                    session_id=self.session_id,
                )
            )
            if self.auto_start and self._connection_token == connection_token:
                command_id: str | None = await self._prepare_and_enqueue_start(
                    connection_token,
                    command_queue,
                    pending_commands,
                )
                if command_id is None:
                    return
            while True:
                if self._connection_token != connection_token:
                    return
                if consumer_task.done() and command_queue.empty():
                    await consumer_task
                    return
                try:
                    response: control_pb2.CoordinatorMessage = await asyncio.wait_for(command_queue.get(), timeout=0.1)
                except TimeoutError:
                    continue
                if (
                    self._connection_token != connection_token
                    or self._command_queue is not command_queue
                ):
                    return
                yield response
        finally:
            consumer_task.cancel()
            await asyncio.gather(consumer_task, return_exceptions=True)
            self._pending_commands.pop(connection_token, None)
            self._pending_configurations.pop(connection_token, None)
            if self._connection_token == connection_token:
                self._connection_token = None
                self._control_peer = None
                self._command_queue = None
                with self._health_lock:
                    self._health.state = "disconnected"
                self._persist_live_observations(hello.recording.recording_id)

    async def _consume_control(
        self,
        request_iterator: AsyncIterator[control_pb2.NodeMessage],
        connection_token: str,
        pending_commands: set[str],
        pending_configurations: set[str],
    ) -> None:
        """Consume acknowledgements and status updates for one Control RPC."""
        async for message in request_iterator:
            coordinator_receive_ns: int = time.monotonic_ns()
            if self._connection_token != connection_token:
                return
            message_type: str | None = message.WhichOneof("msg")
            if message_type == "ack":
                ack: control_pb2.CommandAck = message.ack
                if ack.command_id in pending_commands:
                    pending_commands.discard(ack.command_id)
                    with self._health_lock:
                        self._health.last_ack_state = ack.applied_state
                        self._health.last_error = ack.error
            elif message_type == "status":
                self._apply_status(message.status)
            elif message_type == "configure_ack":
                configure_ack: control_pb2.ConfigureAck = message.configure_ack
                if configure_ack.command_id in pending_configurations:
                    pending_configurations.discard(configure_ack.command_id)
                    self._apply_configuration(configure_ack.applied)
            elif message_type == "calibration":
                self._apply_calibration(message.calibration)
            elif message_type == "time_pong":
                pong: control_pb2.TimePong = message.time_pong
                self._time_pongs.append((
                    pong.ping_id,
                    pong.coordinator_send_ns,
                    pong.node_receive_ns,
                    pong.node_send_ns,
                    coordinator_receive_ns,
                ))

    def _apply_calibration(self, report: calibration_pb2.CalibrationReport) -> None:
        """Validate and publish one epoch-scoped camera-rig report."""
        with self._health_lock:
            supported_streams: frozenset[str] = frozenset(
                stream_id
                for stream_id, capability in self._health.capabilities.items()
                if capability.supported
            )
            allowed_streams: frozenset[str] = allowed_calibration_streams(
                self._health.camera,
                supported_streams,
            )
            admission: CalibrationAdmission = self._calibrations.accept(
                report,
                allowed_streams,
            )
            self._health.observed_drops += admission.rejected_count
            if admission.rejection_reasons:
                self._health.last_error = admission.rejection_reasons[-1]
        for event in admission.events:
            self._on_calibration(event)

    def _apply_configuration(
        self,
        applied: capability_pb2.AppliedConfiguration,
    ) -> None:
        """Store one complete token-gated applied configuration."""
        with self._health_lock:
            self._health.applied_configuration = self._validated_applied_configuration(
                applied.streams
            )

    def _validated_applied_configuration(
        self,
        streams: Iterable[capability_pb2.AppliedStreamConfig],
    ) -> dict[str, AppliedStreamStatus]:
        """Validate node-reported applied state against advertised capability."""
        validated: dict[str, AppliedStreamStatus] = {}
        for stream in streams:
            capability: CapabilityStatus | None = self._health.capabilities.get(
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

    def _apply_status(self, status: control_pb2.NodeStatus) -> None:
        """Apply one node-owned health update.

        V3 stream telemetry augments the legacy aggregate fields.
        """
        state_names: dict[int, HealthState] = {
            control_pb2.NODE_STATE_READY: "ready",
            control_pb2.NODE_STATE_STREAMING: "streaming",
            control_pb2.NODE_STATE_ERROR: "error",
        }
        recording_to_persist: str = ""
        with self._health_lock:
            previous_state: HealthState = self._health.state
            previous_recording: RecordingStatus = self._health.recording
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
            self._health.state = state_names.get(status.state, "connected")
            self._calibrations.observe_epoch(self.session_id, status.stream_epoch)
            self._health.stream_epoch = status.stream_epoch
            self._health.last_sequence = status.last_sequence
            self._health.local_drops = status.local_drops
            self._health.last_capture_to_send_ns = status.last_capture_to_send_ns
            self._health.last_error = status.last_error
            self._health.thermal_state = THERMAL_STATE_NAMES.get(
                status.thermal_state,
                "unspecified",
            )
            self._health.battery_level = status.battery_level
            self._health.recording = updated_recording
            self._health.applied_configuration = self._validated_applied_configuration(
                status.applied_configuration.streams
            )
            for stream_health in self._health.streams.values():
                stream_health.local_drops = 0
                stream_health.queue_depth = 0
                stream_health.reported_rate_hz = 0.0
            telemetry: capability_pb2.StreamTelemetry
            for telemetry in status.streams:
                capability: CapabilityStatus | None = self._health.capabilities.get(
                    telemetry.stream_id
                )
                if capability is None or not capability.supported:
                    continue
                stream_health: StreamHealth = self._health.streams.setdefault(
                    telemetry.stream_id,
                    StreamHealth(),
                )
                stream_health.local_drops = telemetry.local_drops
                stream_health.queue_depth = telemetry.queue_depth
                stream_health.reported_rate_hz = telemetry.rate_hz
            if self._health.state == "streaming" and previous_state != "streaming":
                self._streaming_since_monotonic = time.monotonic()
            elif self._health.state != "streaming":
                self._streaming_since_monotonic = None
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
            should_emit=lambda identity: self.supports_stream(identity.stream_id),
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
            should_emit=lambda identity: self.supports_stream(identity.stream_id),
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
        fence: ControlFence = await self._require_active_peer(context, stream_name)
        received_count: int = 0
        async for sample in request_iterator:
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

    async def _require_active_peer(self, context: Any, stream_name: str) -> ControlFence:
        """Capture the Control owner of a data RPC sharing its transport peer."""
        active_peer: str | None = self._control_peer
        connection_token: str | None = self._connection_token
        if active_peer is None or connection_token is None or context.peer() != active_peer:
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"{stream_name} RPC must share the active Control connection",
            )
        return ControlFence(
            connection_token=connection_token,
            generation=self._control_generation,
            camera=self.camera,
        )

    async def _accept_identity(
        self,
        identity: common_pb2.SampleIdentity,
        context: Any,
        stream_name: StreamName,
        fence: ControlFence,
    ) -> Admission | None:
        """Apply generation, mode, capability, identity, and ordering rules."""
        if (
            context.peer() != self._control_peer
            or self._connection_token != fence.connection_token
            or self._control_generation != fence.generation
        ):
            result: Admission | Rejection = Rejection(
                kind="superseded",
                reason=f"{stream_name} RPC belongs to a superseded Control generation",
            )
        else:
            with self._health_lock:
                active_node_id: str = self._health.node_id
                recording_id: str = self._health.recording.recording_id
                capability: CapabilityStatus | None = self._health.capabilities.get(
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
            self._health.observed_drops += 1
            if result.kind == "unsupported":
                expected_health: StreamHealth | None = self._health.streams.get(
                    identity.stream_id
                )
                if expected_health is not None:
                    expected_health.observed_drops += 1
            else:
                self._stream_health(identity).observed_drops += 1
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
            with self._health_lock:
                recording_id = self._health.recording.recording_id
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
        is_video: bool = identity.stream_id.startswith("video/")
        if is_video:
            self._sample_times.append(receive_monotonic)
        stream_key: tuple[str, str] = (identity.node_id, identity.stream_id)
        stream_times: deque[float] = self._stream_sample_times.setdefault(
            stream_key,
            deque(maxlen=ROLLING_SAMPLE_COUNT),
        )
        stream_times.append(receive_monotonic)
        rate_hz: float = _rolling_rate(self._sample_times)
        stream_rate_hz: float = _rolling_rate(stream_times)
        if is_video and capture_to_send_ns is not None:
            capture_to_send_ms: float = capture_to_send_ns / 1_000_000.0
            if len(self._capture_to_send_ms) == ROLLING_SAMPLE_COUNT:
                self._capture_to_send_ms_sum -= self._capture_to_send_ms[0]
            self._capture_to_send_ms.append(capture_to_send_ms)
            self._capture_to_send_ms_sum += capture_to_send_ms
        with self._health_lock:
            stream_health: StreamHealth = self._stream_health(identity)
            stream_health.stream_epoch = identity.stream_epoch
            stream_health.last_sequence = identity.sequence
            stream_health.sample_count += 1
            stream_health.keyframe_count += int(keyframe)
            stream_health.observed_drops += gap
            stream_health.last_sample_monotonic = receive_monotonic
            stream_health.approx_rate_hz = stream_rate_hz
            self._health.observed_drops += gap
            if is_video:
                self._calibrations.observe_epoch(
                    self.session_id,
                    identity.stream_epoch,
                )
                self._health.stream_epoch = identity.stream_epoch
                self._health.last_sequence = identity.sequence
                self._health.sample_count += 1
                self._health.keyframe_count += int(keyframe)
                self._health.last_sample_monotonic = receive_monotonic
                self._health.approx_rate_hz = rate_hz
                if capture_to_send_ns is not None:
                    self._health.last_capture_to_send_ns = capture_to_send_ns
                    self._health.capture_to_send_ms_mean = (
                        self._capture_to_send_ms_sum / len(self._capture_to_send_ms)
                    )
                    self._health.capture_to_send_ms_max = max(self._capture_to_send_ms)

    def _stream_health(
        self,
        identity: common_pb2.SampleIdentity,
    ) -> StreamHealth:
        """Return mutable health for an identity while the health lock is held."""
        return self._health.streams.setdefault(identity.stream_id, StreamHealth())
