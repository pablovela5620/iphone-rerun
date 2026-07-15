"""Async gRPC coordinator for the V4 sensor protocol."""

import asyncio
import math
import time
from _thread import LockType
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import Any, Final, Literal, TypeAlias
from uuid import uuid4

import grpc

from iphone_rerun.association import AssociationStats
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
)
from iphone_rerun.status import ThermalStatus
from iphone_rerun.streams import (
    ARKIT_CAMERA,
    CONFIDENCE_ARKIT,
    DEPTH_ARKIT,
    DEPTH_LIDAR,
    DUAL_CAMERA,
    IMU_MOTION,
    POSE_ARKIT,
    POSE_MOTION,
    VIDEO_ULTRAWIDE,
    VIDEO_WIDE,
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

# Exact camera-mode -> stream-id admission contract for camera-specific RPCs.
_ALLOWED_STREAMS_BY_CAMERA: Final[dict[str, dict[str, frozenset[str]]]] = {
    "video": {
        ARKIT_CAMERA: frozenset({VIDEO_WIDE}),
        DUAL_CAMERA: frozenset({VIDEO_WIDE, VIDEO_ULTRAWIDE}),
    },
    "pose": {
        ARKIT_CAMERA: frozenset({POSE_ARKIT}),
        DUAL_CAMERA: frozenset({POSE_MOTION}),
    },
    "depth": {
        ARKIT_CAMERA: frozenset({DEPTH_ARKIT}),
        DUAL_CAMERA: frozenset({DEPTH_LIDAR}),
    },
    "confidence": {
        ARKIT_CAMERA: frozenset({CONFIDENCE_ARKIT}),
        DUAL_CAMERA: frozenset(),
    },
}


@dataclass(frozen=True, slots=True)
class ControlFence:
    """Immutable Control ownership captured when a data RPC starts."""

    connection_token: str
    """Opaque token identifying the owning Control RPC."""
    generation: int
    """Monotonic generation of the owning Control RPC."""
    camera: str
    """Camera mode advertised by the owning Control hello."""

HealthState: TypeAlias = Literal[
    "disconnected", "connected", "ready", "streaming", "stalled", "error"
]


def _rolling_rate(times: deque[float]) -> float:
    """Return the event rate represented by a rolling timestamp window."""
    if len(times) < 2:
        return 0.0
    elapsed: float = times[-1] - times[0]
    if elapsed <= 0.0:
        return 0.0
    return (len(times) - 1) / elapsed


def _validate_image_layout(
    width: int,
    height: int,
    row_stride: int,
    bytes_per_pixel: int,
    data: bytes,
) -> bool:
    """Return whether an image payload has valid dimensions, stride, and size."""
    return (
        width > 0
        and height > 0
        and row_stride >= width * bytes_per_pixel
        and len(data) == row_stride * height
    )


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


@dataclass(frozen=True, slots=True)
class CapabilityHealth:
    """One node-advertised stream capability."""

    supported: bool
    """Whether the stream can be produced on this device."""
    detail: str
    """Human-readable capability detail."""


@dataclass(frozen=True, slots=True)
class AppliedStreamHealth:
    """One node-applied stream configuration."""

    enabled: bool
    """Whether the stream is currently enabled."""
    supported: bool
    """Whether the node supports the stream."""
    detail: str
    """Human-readable application detail."""


@dataclass(frozen=True, slots=True)
class RecordingHealth:
    """Node-owned local recording state surfaced by the coordinator."""

    recording_id: str = ""
    """Stable node-generated recording identifier."""
    active: bool = False
    """Whether device-local recording is active."""
    segment_index: int = 0
    """Currently open or most recent segment index."""
    incomplete: bool = False
    """Whether the recording has a known authoritative gap or partial."""
    detail: str = ""
    """Machine-readable incomplete-state detail."""


@dataclass(frozen=True, slots=True)
class CalibrationHealth:
    """Latest epoch calibration for one advertised video stream."""

    session_id: str
    """Coordinator session for which this calibration is valid."""
    stream_epoch: int
    """Capture epoch for which this calibration is valid."""
    intrinsics_fx_fy_cx_cy: tuple[float, float, float, float]
    """Focal lengths and principal point at streamed resolution."""
    resolution_wh: tuple[int, int]
    """Streamed width and height."""
    parent_stream_id: str
    """Reference stream id, or empty for the rig root."""
    parent_from_camera: tuple[float, ...]
    """Column-major 4x4 camera-to-parent transform, or empty."""
    calibration_id: int
    """Node-owned calibration revision."""


def _recording_from_proto(recording: control_pb2.RecordingState) -> RecordingHealth:
    """Map a protobuf recording state into the domain health boundary."""
    return RecordingHealth(
        recording_id=recording.recording_id,
        active=recording.active,
        segment_index=recording.segment_index,
        incomplete=recording.incomplete,
        detail=recording.detail,
    )


def _applied_from_proto(
    streams: Iterable[capability_pb2.AppliedStreamConfig],
) -> dict[str, AppliedStreamHealth]:
    """Map protobuf applied-stream values into the domain health boundary."""
    return {
        stream.stream_id: AppliedStreamHealth(
            enabled=stream.enabled,
            supported=stream.supported,
            detail=stream.detail,
        )
        for stream in streams
    }


@dataclass(slots=True)
class NodeHealth:
    """Observable coordinator snapshot for the current or latest node.

    Flat stream fields describe the video stream; ``streams`` contains
    per-stream detail. Observed drops remain aggregated across all streams.
    """

    state: HealthState = "disconnected"
    """Coordinator-derived lifecycle state."""
    session_id: str = ""
    """Coordinator process session identifier."""
    node_id: str = ""
    """Stable sensor-node identifier."""
    model: str = ""
    """Device model reported during handshake."""
    camera: str = ""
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
    capabilities: dict[str, CapabilityHealth] = field(default_factory=dict)
    """Capabilities advertised by the current node."""
    calibrations: dict[str, CalibrationHealth] = field(default_factory=dict)
    """Latest reported calibration keyed by video stream id."""
    applied_configuration: dict[str, AppliedStreamHealth] = field(default_factory=dict)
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
    recording: RecordingHealth = field(default_factory=RecordingHealth)
    """Latest node-owned device-local recording state."""

    def last_frame_age_seconds(self, now: float) -> float | None:
        """Return elapsed time since the latest accepted sample.

        Args:
            now: Current coordinator monotonic time.

        Returns:
            Age in seconds, or None before any sample has arrived.
        """
        if self.last_sample_monotonic is None:
            return None
        return max(0.0, now - self.last_sample_monotonic)


class CoordinatorServer(service_pb2_grpc.CoordinatorServiceServicer):
    """V4 coordinator service and its process-lifetime session state."""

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
        self._observed_identities_by_recording: dict[str, set[ObservedIdentity]] = {}
        self.session_id: str = uuid4().hex
        self._server: grpc.aio.Server | None = None
        self._health: NodeHealth = NodeHealth(session_id=self.session_id)
        self._health_lock: LockType = Lock()
        self._command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] | None = None
        self._connection_token: str | None = None
        self._control_generation: int = 0
        self._control_peer: str | None = None
        self._pending_commands: dict[str, set[str]] = {}
        self._pending_configurations: dict[str, set[str]] = {}
        self._sample_times: deque[float] = deque(maxlen=ROLLING_SAMPLE_COUNT)
        self._stream_sample_times: dict[tuple[str, str], deque[float]] = {}
        self._capture_to_send_ms: deque[float] = deque(maxlen=ROLLING_SAMPLE_COUNT)
        self._capture_to_send_ms_sum: float = 0.0
        self._stale_session_logged: bool = False
        self._streaming_since_monotonic: float | None = None
        self._highest_epochs: dict[tuple[str, str], int] = {}
        self._last_sequences: dict[tuple[str, str, int], int] = {}
        self._last_capture_ids: dict[tuple[str, str, int], int] = {}
        self._highest_source_timestamps: dict[tuple[str, str, str], int] = {}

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
            snapshot.calibrations = dict(self._health.calibrations)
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
    def camera(self) -> str:
        """Return the current capture source without building a snapshot."""
        with self._health_lock:
            return self._health.camera

    def supports_stream(self, stream_id: str) -> bool:
        """Return whether the current node truthfully advertises a stream."""
        with self._health_lock:
            capability: CapabilityHealth | None = self._health.capabilities.get(stream_id)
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
            camera_mode: str = self.camera
            prepared: bool = await asyncio.get_running_loop().run_in_executor(
                None,
                self._on_capture_start,
                camera_mode,
            )
            if not prepared:
                raise RuntimeError("capture preparation failed; retry START")
            if (
                self._connection_token != connection_token
                or self._command_queue is not command_queue
                or self._pending_commands.get(connection_token) is not pending_commands
            ):
                raise RuntimeError("connection changed while preparing START; retry")
        return self._enqueue_command(command_type, command_queue, pending_commands)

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
        if hello.protocol_version != control_pb2.PROTOCOL_VERSION_5:
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"node protocol version {hello.protocol_version}; coordinator protocol version {control_pb2.PROTOCOL_VERSION_5}",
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
        # Source timestamps are comparable only within one node boot, and a
        # reboot always produces a new hello (mach_absolute restarts near
        # zero). Stale-sample regressions this guard exists for cannot cross
        # a Control connection: their RPCs die with the old peer.
        self._highest_source_timestamps = {
            key: timestamp
            for key, timestamp in self._highest_source_timestamps.items()
            if key[0] != hello.node_id
        }
        with self._health_lock:
            self._health.state = "connected"
            self._health.node_id = hello.node_id
            self._health.model = hello.model
            self._health.camera = hello.camera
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
            self._health.capabilities = {
                stream.stream_id: CapabilityHealth(
                    supported=stream.supported,
                    detail=stream.detail,
                )
                for stream in hello.capabilities.streams
            }
            self._health.calibrations = {}
            self._health.last_error = ""
            self._health.recording = _recording_from_proto(hello.recording)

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
                    protocol_version=control_pb2.PROTOCOL_VERSION_5,
                    session_id=self.session_id,
                )
            )
            if self.auto_start and self._connection_token == connection_token:
                camera_mode: str = self.camera
                prepared: bool = await asyncio.get_running_loop().run_in_executor(
                    None,
                    self._on_capture_start,
                    camera_mode,
                )
                if not prepared:
                    return
                if (
                    self._connection_token != connection_token
                    or self._command_queue is not command_queue
                    or self._pending_commands.get(connection_token) is not pending_commands
                ):
                    return
                self._enqueue_command(
                    control_pb2.COMMAND_TYPE_START,
                    command_queue,
                    pending_commands,
                )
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

    def _apply_calibration(self, report: calibration_pb2.CalibrationReport) -> None:
        """Validate and publish one epoch-scoped camera-rig report."""
        with self._health_lock:
            # The report rides the ordered control stream right after the
            # start ack, so it can arrive BEFORE the first status or sample
            # teaches health the new epoch. Only regressions are stale;
            # a future epoch is the capture that is about to stream.
            if (
                report.node_id != self._health.node_id
                or report.session_id != self.session_id
                or report.stream_epoch < self._health.stream_epoch
            ):
                self._health.observed_drops += len(report.cameras)
                return
            events: list[CalibrationEvent] = []
            for camera in report.cameras:
                capability: CapabilityHealth | None = self._health.capabilities.get(camera.stream_id)
                calibration_stream_matches: bool = (
                    camera.stream_id.startswith("video/")
                    or (
                        camera.stream_id == DEPTH_LIDAR
                        and self._health.camera == DUAL_CAMERA
                    )
                )
                if (
                    not calibration_stream_matches
                    or capability is None
                    or not capability.supported
                ):
                    self._health.observed_drops += 1
                    continue
                event: CalibrationEvent = CalibrationEvent.from_camera_proto(
                    camera,
                    node_id=report.node_id,
                    session_id=report.session_id,
                    stream_epoch=report.stream_epoch,
                )
                self._health.calibrations[camera.stream_id] = CalibrationHealth(
                    session_id=report.session_id,
                    stream_epoch=report.stream_epoch,
                    intrinsics_fx_fy_cx_cy=event.intrinsics_fx_fy_cx_cy,
                    resolution_wh=event.resolution_wh,
                    parent_stream_id=event.parent_stream_id,
                    parent_from_camera=event.parent_from_camera,
                    calibration_id=event.calibration_id,
                )
                events.append(event)
        for event in events:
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
    ) -> dict[str, AppliedStreamHealth]:
        """Validate node-reported applied state against advertised capability."""
        validated: dict[str, AppliedStreamHealth] = {}
        for stream in streams:
            capability: CapabilityHealth | None = self._health.capabilities.get(
                stream.stream_id
            )
            if capability is None:
                continue
            validated[stream.stream_id] = AppliedStreamHealth(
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
            previous_recording: RecordingHealth = self._health.recording
            updated_recording: RecordingHealth = _recording_from_proto(status.recording)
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
            if status.stream_epoch != self._health.stream_epoch:
                self._health.calibrations = {
                    stream_id: calibration
                    for stream_id, calibration in self._health.calibrations.items()
                    if calibration.session_id == self.session_id
                    and calibration.stream_epoch == status.stream_epoch
                }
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
                capability: CapabilityHealth | None = self._health.capabilities.get(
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
        fence: ControlFence = await self._require_active_peer(context, "video")
        received_count: int = 0
        async for sample in request_iterator:
            identity: common_pb2.SampleIdentity = sample.identity
            acceptance: tuple[int, float, str, int] | None = await self._accept_identity(
                identity,
                context,
                "video",
                fence,
            )
            if acceptance is None:
                continue
            gap: int = acceptance[0]
            receive_monotonic: float = acceptance[1]
            event: VideoSampleEvent = VideoSampleEvent(
                node_id=identity.node_id,
                stream_id=identity.stream_id,
                session_id=identity.session_id,
                stream_epoch=identity.stream_epoch,
                sequence=identity.sequence,
                capture_id=identity.capture_id,
                source_timestamp_ns=identity.source_timestamp_ns,
                clock_domain_id=identity.clock_domain_id,
                keyframe=sample.keyframe,
                codec_config_id=sample.codec_config_id,
                payload=sample.payload,
                send_timestamp_ns=sample.send_timestamp_ns,
                receive_monotonic=receive_monotonic,
                admission_camera=acceptance[2],
                control_generation=acceptance[3],
            )
            self._on_sample(event)
            received_count += 1
            capture_to_send_ns: int = sample.send_timestamp_ns - identity.source_timestamp_ns
            self._record_accepted_sample(
                identity=identity,
                receive_monotonic=receive_monotonic,
                gap=gap,
                keyframe=sample.keyframe,
                capture_to_send_ns=capture_to_send_ns,
            )
        return video_pb2.VideoStreamSummary(received_count=received_count)

    async def StreamPoses(
        self,
        request_iterator: AsyncIterator[pose_pb2.PoseSample],
        context: Any,
    ) -> pose_pb2.PoseStreamSummary:
        """Accept one ordered client-streaming full-pose or attitude RPC."""
        fence: ControlFence = await self._require_active_peer(context, "pose")
        received_count: int = 0
        async for sample in request_iterator:
            identity: common_pb2.SampleIdentity = sample.identity
            await self._validate_pose_sample(sample, context)
            acceptance: tuple[int, float, str, int] | None = await self._accept_identity(
                identity,
                context,
                "pose",
                fence,
            )
            if acceptance is None:
                continue
            gap: int = acceptance[0]
            receive_monotonic: float = acceptance[1]
            event: PoseSampleEvent = PoseSampleEvent(
                node_id=identity.node_id,
                stream_id=identity.stream_id,
                session_id=identity.session_id,
                stream_epoch=identity.stream_epoch,
                sequence=identity.sequence,
                capture_id=identity.capture_id,
                source_timestamp_ns=identity.source_timestamp_ns,
                clock_domain_id=identity.clock_domain_id,
                translation=(
                    None
                    if identity.stream_id == POSE_MOTION
                    else (
                        sample.pose.translation_x,
                        sample.pose.translation_y,
                        sample.pose.translation_z,
                    )
                ),
                quaternion_xyzw=(
                    sample.pose.quaternion_x,
                    sample.pose.quaternion_y,
                    sample.pose.quaternion_z,
                    sample.pose.quaternion_w,
                ),
                intrinsics_fx_fy_cx_cy=(
                    (
                        sample.intrinsics.fx,
                        sample.intrinsics.fy,
                        sample.intrinsics.cx,
                        sample.intrinsics.cy,
                    )
                    if sample.HasField("intrinsics")
                    else None
                ),
                resolution_wh=(
                    (sample.intrinsics.width, sample.intrinsics.height)
                    if sample.HasField("intrinsics")
                    else None
                ),
                receive_monotonic=receive_monotonic,
                admission_camera=acceptance[2],
                control_generation=acceptance[3],
            )
            self._on_pose(event)
            received_count += 1
            self._record_accepted_sample(
                identity=identity,
                receive_monotonic=receive_monotonic,
                gap=gap,
            )
        return pose_pb2.PoseStreamSummary(received_count=received_count)

    async def StreamImu(
        self,
        request_iterator: AsyncIterator[imu_pb2.ImuSample],
        context: Any,
    ) -> imu_pb2.ImuStreamSummary:
        """Accept one ordered client-streaming raw IMU RPC."""
        fence: ControlFence = await self._require_active_peer(context, "imu")
        received_count: int = 0
        async for sample in request_iterator:
            identity: common_pb2.SampleIdentity = sample.identity
            acceptance: tuple[int, float, str, int] | None = await self._accept_identity(
                identity, context, "imu", fence
            )
            if acceptance is None:
                continue
            event: ImuSampleEvent = ImuSampleEvent(
                node_id=identity.node_id,
                stream_id=identity.stream_id,
                session_id=identity.session_id,
                stream_epoch=identity.stream_epoch,
                sequence=identity.sequence,
                capture_id=identity.capture_id,
                source_timestamp_ns=identity.source_timestamp_ns,
                clock_domain_id=identity.clock_domain_id,
                receive_monotonic=acceptance[1],
                admission_camera=acceptance[2],
                control_generation=acceptance[3],
                acceleration_xyz=(sample.accel_x, sample.accel_y, sample.accel_z),
                angular_velocity_xyz=(sample.gyro_x, sample.gyro_y, sample.gyro_z),
            )
            self._on_imu(event)
            received_count += 1
            self._record_accepted_sample(identity, acceptance[1], acceptance[0])
        return imu_pb2.ImuStreamSummary(received_count=received_count)

    async def StreamDepth(
        self,
        request_iterator: AsyncIterator[depth_pb2.DepthSample],
        context: Any,
    ) -> depth_pb2.DepthStreamSummary:
        """Accept one ordered client-streaming uint16 millimeter depth RPC."""
        fence: ControlFence = await self._require_active_peer(context, "depth")
        received_count: int = 0
        async for sample in request_iterator:
            await self._validate_depth_sample(sample, context)
            identity: common_pb2.SampleIdentity = sample.identity
            acceptance: tuple[int, float, str, int] | None = await self._accept_identity(
                identity, context, "depth", fence
            )
            if acceptance is None:
                continue
            event: DepthSampleEvent = DepthSampleEvent(
                node_id=identity.node_id,
                stream_id=identity.stream_id,
                session_id=identity.session_id,
                stream_epoch=identity.stream_epoch,
                sequence=identity.sequence,
                capture_id=identity.capture_id,
                source_timestamp_ns=identity.source_timestamp_ns,
                clock_domain_id=identity.clock_domain_id,
                receive_monotonic=acceptance[1],
                width=sample.width,
                height=sample.height,
                row_stride_bytes=sample.row_stride_bytes,
                unit_scale=sample.unit_scale,
                invalid_value=sample.invalid_value,
                data=sample.data,
                admission_camera=acceptance[2],
                control_generation=acceptance[3],
            )
            if self.supports_stream(identity.stream_id):
                self._on_depth(event)
            received_count += 1
            self._record_accepted_sample(identity, acceptance[1], acceptance[0])
        return depth_pb2.DepthStreamSummary(received_count=received_count)

    async def StreamConfidence(
        self,
        request_iterator: AsyncIterator[depth_pb2.ConfidenceSample],
        context: Any,
    ) -> depth_pb2.ConfidenceStreamSummary:
        """Accept one ordered client-streaming ARKit confidence RPC."""
        fence: ControlFence = await self._require_active_peer(context, "confidence")
        received_count: int = 0
        async for sample in request_iterator:
            if not _validate_image_layout(
                sample.width,
                sample.height,
                sample.row_stride_bytes,
                1,
                sample.data,
            ):
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "invalid confidence image layout")
            identity: common_pb2.SampleIdentity = sample.identity
            acceptance: tuple[int, float, str, int] | None = await self._accept_identity(
                identity, context, "confidence", fence
            )
            if acceptance is None:
                continue
            event: ConfidenceSampleEvent = ConfidenceSampleEvent(
                node_id=identity.node_id,
                stream_id=identity.stream_id,
                session_id=identity.session_id,
                stream_epoch=identity.stream_epoch,
                sequence=identity.sequence,
                capture_id=identity.capture_id,
                source_timestamp_ns=identity.source_timestamp_ns,
                clock_domain_id=identity.clock_domain_id,
                receive_monotonic=acceptance[1],
                width=sample.width,
                height=sample.height,
                row_stride_bytes=sample.row_stride_bytes,
                data=sample.data,
                admission_camera=acceptance[2],
                control_generation=acceptance[3],
            )
            if self.supports_stream(identity.stream_id):
                self._on_confidence(event)
            received_count += 1
            self._record_accepted_sample(identity, acceptance[1], acceptance[0])
        return depth_pb2.ConfidenceStreamSummary(received_count=received_count)

    @staticmethod
    async def _validate_depth_sample(sample: depth_pb2.DepthSample, context: Any) -> None:
        """Reject depth payloads outside the V3 live-wire contract."""
        if (
            sample.encoding != depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE
            or not _validate_image_layout(
                sample.width,
                sample.height,
                sample.row_stride_bytes,
                2,
                sample.data,
            )
            or abs(sample.unit_scale - 0.001) > 1e-9
            or sample.invalid_value != 0
        ):
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "invalid V4 depth image")

    @staticmethod
    async def _validate_pose_sample(sample: pose_pb2.PoseSample, context: Any) -> None:
        """Reject poses that violate their stream-specific measurement contract."""
        identity: common_pb2.SampleIdentity = sample.identity
        quaternion_xyzw: tuple[float, float, float, float] = (
            sample.pose.quaternion_x,
            sample.pose.quaternion_y,
            sample.pose.quaternion_z,
            sample.pose.quaternion_w,
        )
        if not all(math.isfinite(value) for value in quaternion_xyzw) or sum(
            value * value for value in quaternion_xyzw
        ) == 0.0:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "pose quaternion must be finite and nonzero")
        if identity.stream_id == POSE_MOTION:
            translation_xyz: tuple[float, float, float] = (
                sample.pose.translation_x,
                sample.pose.translation_y,
                sample.pose.translation_z,
            )
            if any(value != 0.0 for value in translation_xyz):
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "motion pose translation must be zero")
            if sample.HasField("intrinsics"):
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "motion pose must not include intrinsics")
        elif identity.stream_id == POSE_ARKIT:
            if not sample.HasField("intrinsics"):
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "ARKit pose requires intrinsics")
            intrinsics: pose_pb2.CameraIntrinsics = sample.intrinsics
            values: tuple[float, float, float, float] = (
                intrinsics.fx,
                intrinsics.fy,
                intrinsics.cx,
                intrinsics.cy,
            )
            if (
                not all(math.isfinite(value) for value in values)
                or intrinsics.fx <= 0.0
                or intrinsics.fy <= 0.0
                or intrinsics.width == 0
                or intrinsics.height == 0
            ):
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "ARKit pose intrinsics and resolution must be valid")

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
        stream_name: str,
        fence: ControlFence,
    ) -> tuple[int, float, str, int] | None:
        """Apply generation, mode, capability, identity, and ordering rules."""
        if (
            context.peer() != self._control_peer
            or self._connection_token != fence.connection_token
            or self._control_generation != fence.generation
        ):
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"{stream_name} RPC belongs to a superseded Control generation",
            )
        with self._health_lock:
            active_node_id: str = self._health.node_id
            admission_camera: str = fence.camera
            recording_id: str = self._health.recording.recording_id
            control_generation: int = fence.generation
            admitted_stream_id: str = identity.stream_id
            known_camera: bool = admission_camera in (ARKIT_CAMERA, DUAL_CAMERA)
            allowed_for_known_camera: frozenset[str] = (
                frozenset({IMU_MOTION})
                if stream_name == "imu"
                else _ALLOWED_STREAMS_BY_CAMERA[stream_name].get(admission_camera, frozenset())
            )
            # Legacy/pre-V4.5 unknown camera strings retain advertised video/*
            # and imu/motion only. Camera-specific depth and pose stay fenced.
            stream_matches: bool = (
                identity.stream_id in allowed_for_known_camera
                if known_camera
                else (
                    (stream_name == "video" and identity.stream_id.startswith("video/"))
                    or (stream_name == "imu" and identity.stream_id == IMU_MOTION)
                )
            )
            capability: CapabilityHealth | None = self._health.capabilities.get(
                admitted_stream_id
            )
            if (
                identity.node_id != active_node_id
                or not stream_matches
                or capability is None
                or not capability.supported
            ):
                self._health.observed_drops += 1
                expected_health: StreamHealth | None = self._health.streams.get(
                    admitted_stream_id
                )
                if expected_health is not None:
                    expected_health.observed_drops += 1
                return None
        if identity.session_id != self.session_id:
            with self._health_lock:
                self._health.observed_drops += 1
                self._stream_health(identity).observed_drops += 1
            if not self._stale_session_logged:
                self._stale_session_logged = True
                print(
                    f"warning: dropping stale-session samples ({identity.session_id!r}; current {self.session_id!r})",
                    flush=True,
                )
            return None
        stream_key: tuple[str, str] = (identity.node_id, identity.stream_id)
        timestamp_key: tuple[str, str, str] = (*stream_key, identity.clock_domain_id)
        previous_epoch: int | None = self._highest_epochs.get(stream_key)
        if previous_epoch is not None and identity.stream_epoch < previous_epoch:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "stream epoch regressed")
        previous_source_timestamp: int | None = self._highest_source_timestamps.get(
            timestamp_key
        )
        if (
            previous_source_timestamp is not None
            and identity.source_timestamp_ns < previous_source_timestamp
        ):
            with self._health_lock:
                self._health.observed_drops += 1
                self._stream_health(identity).observed_drops += 1
            return None
        if previous_epoch is None or identity.stream_epoch > previous_epoch:
            self._highest_epochs[stream_key] = identity.stream_epoch
            self._last_sequences = {
                key: sequence
                for key, sequence in self._last_sequences.items()
                if key[:2] != stream_key
            }
            self._last_capture_ids = {
                key: capture_id
                for key, capture_id in self._last_capture_ids.items()
                if key[:2] != stream_key
            }
        sequence_key: tuple[str, str, int] = (*stream_key, identity.stream_epoch)
        previous_sequence: int = self._last_sequences.get(sequence_key, 0)
        if identity.sequence <= previous_sequence:
            with self._health_lock:
                self._health.observed_drops += 1
                self._stream_health(identity).observed_drops += 1
            return None
        gap: int = max(0, identity.sequence - previous_sequence - 1)
        self._last_sequences[sequence_key] = identity.sequence
        previous_capture_id: int = self._last_capture_ids.get(sequence_key, 0)
        if identity.capture_id == 0 or identity.capture_id <= previous_capture_id:
            with self._health_lock:
                self._health.observed_drops += 1
                self._stream_health(identity).observed_drops += 1
            return None
        self._last_capture_ids[sequence_key] = identity.capture_id
        self._highest_source_timestamps[timestamp_key] = identity.source_timestamp_ns
        if recording_id:
            self._observed_identities_by_recording.setdefault(recording_id, set()).add(
                ObservedIdentity(
                    node_id=identity.node_id,
                    stream_id=identity.stream_id,
                    epoch=identity.stream_epoch,
                    sequence=identity.sequence,
                    capture_id=identity.capture_id,
                    source_timestamp_ns=identity.source_timestamp_ns,
                )
            )
        return gap, time.monotonic(), admission_camera, control_generation

    def _persist_live_observations(self, recording_id: str = "") -> None:
        """Persist this coordinator session's accepted live identities."""
        if not recording_id:
            with self._health_lock:
                recording_id = self._health.recording.recording_id
        if not recording_id:
            return
        sidecar_path: Path = self._observation_root / f"{self.session_id}-{recording_id}.json"
        identities: set[ObservedIdentity] = set(
            self._observed_identities_by_recording.get(recording_id, set())
        )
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
        self._observed_identities_by_recording.pop(recording_id, None)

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
                if identity.stream_epoch != self._health.stream_epoch:
                    self._health.calibrations = {
                        stream_id: calibration
                        for stream_id, calibration in self._health.calibrations.items()
                        if calibration.session_id == self.session_id
                        and calibration.stream_epoch == identity.stream_epoch
                    }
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
