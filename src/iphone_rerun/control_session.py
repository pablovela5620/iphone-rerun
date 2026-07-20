"""Control RPC generations, welcome reconciliation, and time-sync glue."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any
from uuid import uuid4

import grpc

from iphone_rerun.capture_session import (
    Noop,
    ReplayStart,
    ReplayStop,
    StartNewCapture,
    WelcomeAction,
    CaptureController,
    reconcile_on_welcome,
)
from iphone_rerun.clock_map import ClockRegistry
from iphone_rerun.data_streams import DataStreams
from iphone_rerun.health_store import HealthStore
from iphone_rerun.node_registry import NodeConnection, NodeRegistry
from iphone_rerun.samples import CalibrationEvent
from iphone_rerun.streams import CONFIDENCE_ARKIT, DEPTH_ARKIT, DEPTH_LIDAR
from iphone_rerun.time_sync_session import TimeSyncSession, TimeSyncUpdate
from iphone_rerun.v1 import capability_pb2, control_pb2


class ControlSession:
    """Own Control generations and their reliable command orchestration."""

    def __init__(
        self,
        *,
        session_id: str,
        registry: NodeRegistry,
        health: HealthStore,
        capture: CaptureController,
        data_streams: DataStreams,
        clock_registry: ClockRegistry,
        auto_start: Callable[[], bool],
        on_calibration: Callable[[CalibrationEvent], None],
        enable_depth: bool = True,
    ) -> None:
        """Wire one Control owner to the process-lifetime components."""
        self.session_id: str = session_id
        self.registry: NodeRegistry = registry
        self.health: HealthStore = health
        self.capture: CaptureController = capture
        self.data_streams: DataStreams = data_streams
        self.clock_registry: ClockRegistry = clock_registry
        self.auto_start: Callable[[], bool] = auto_start
        self.on_calibration: Callable[[CalibrationEvent], None] = on_calibration
        self.enable_depth: bool = enable_depth

    def _queue_depth_enable(self, connection: NodeConnection) -> None:
        """Ask one welcomed node to enable its supported depth streams.

        Phones ship depth and confidence disabled by default; nodes without the
        capability mark the request unsupported and change nothing.
        """
        command_id: str = uuid4().hex
        connection.pending_configurations.add(command_id)
        connection.queue.put_nowait(
            control_pb2.CoordinatorMessage(
                configure=control_pb2.Configure(
                    command_id=command_id,
                    request=capability_pb2.ConfigurationRequest(
                        streams=[
                            capability_pb2.StreamConfigRequest(stream_id=stream_id, enabled=True)
                            for stream_id in (DEPTH_ARKIT, DEPTH_LIDAR, CONFIDENCE_ARKIT)
                        ]
                    ),
                )
            )
        )

    async def request_configuration(self, streams: dict[str, bool]) -> str:
        """Request a complete stream configuration from every connected node."""
        connections: list[NodeConnection] = self.registry.connections()
        if not connections:
            raise RuntimeError("no node is connected")
        command_id: str = uuid4().hex
        configure: control_pb2.Configure = control_pb2.Configure(
            command_id=command_id,
            request=capability_pb2.ConfigurationRequest(
                streams=[
                    capability_pb2.StreamConfigRequest(
                        stream_id=stream_id,
                        enabled=enabled,
                    )
                    for stream_id, enabled in sorted(streams.items())
                ]
            ),
        )
        for connection in connections:
            connection.pending_configurations.add(command_id)
            connection.queue.put_nowait(control_pb2.CoordinatorMessage(configure=configure))
        return command_id

    async def request_delete_recordings(self, node_id: str | None = None) -> str:
        """Request local recording deletion from one node or every node."""
        connections: list[NodeConnection]
        if node_id is None or node_id == "all":
            connections = self.registry.connections()
        else:
            selected_connection: NodeConnection | None = self.registry.get(node_id)
            connections = [] if selected_connection is None else [selected_connection]
        if not connections:
            raise RuntimeError("no matching node is connected")
        command_id: str = uuid4().hex
        for connection in connections:
            connection.enqueue_command(
                control_pb2.COMMAND_TYPE_DELETE_RECORDINGS,
                command_id=command_id,
            )
        return command_id

    async def send_time_ping(self, node_id: str | None = None) -> str:
        """Queue one NTP-style time ping for one connected node."""
        connections: list[NodeConnection] = self.registry.connections()
        if node_id is None:
            if len(connections) != 1:
                raise RuntimeError("node_id is required unless exactly one node is connected")
            connection: NodeConnection | None = connections[0]
        else:
            connection = self.registry.get(node_id)
        if connection is None or connection.time_sync is None:
            raise RuntimeError("no node is connected")
        return connection.time_sync.send_ping(advance_refresh=True)

    def register_node(self, connection: NodeConnection) -> str:
        """Register a synthetic or accepted Control connection through one seam."""
        node_id: str = self.registry.register(connection)
        connection.time_sync = self._make_time_sync(connection)
        return node_id

    async def control(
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
        connection: NodeConnection = self.registry.new_connection(hello, peer=context.peer())
        connection.time_sync = self._make_time_sync(connection)
        consumer_task: asyncio.Task[None] = asyncio.create_task(
            self._consume_control(request_iterator, node_id, connection)
        )
        try:
            yield control_pb2.CoordinatorMessage(
                welcome=control_pb2.Welcome(
                    protocol_version=control_pb2.PROTOCOL_VERSION_6,
                    session_id=self.session_id,
                )
            )
            if not self.registry.is_current(node_id, connection):
                return
            action: WelcomeAction = reconcile_on_welcome(
                hello,
                self.capture.state,
                self.capture.session_stopped(node_id, hello.recording.recording_id),
                auto_start=self.auto_start(),
            )
            if isinstance(action, ReplayStart):
                if action.command_id not in connection.pending_commands:
                    connection.enqueue_command(
                        control_pb2.COMMAND_TYPE_START,
                        command_id=action.command_id,
                    )
            elif isinstance(action, ReplayStop):
                connection.enqueue_command(
                    control_pb2.COMMAND_TYPE_STOP,
                    command_id=action.command_id,
                )
            elif isinstance(action, StartNewCapture):
                try:
                    await self.capture.start()
                except RuntimeError:
                    return
            elif not isinstance(action, Noop):
                raise AssertionError(f"unhandled welcome action: {action!r}")
            if self.enable_depth:
                self._queue_depth_enable(connection)
            if connection.time_sync is not None:
                connection.time_sync.start()
            while True:
                if not self.registry.is_current(node_id, connection):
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
                if not self.registry.is_current(node_id, connection):
                    return
                yield response
        finally:
            consumer_task.cancel()
            await asyncio.gather(consumer_task, return_exceptions=True)
            if connection.time_sync is not None:
                await connection.time_sync.stop()
            recording_id: str | None = self.registry.supersede(node_id, connection)
            if recording_id is not None:
                self.clock_registry.clear_node(node_id)
                self.data_streams.persist_live_observations(recording_id)

    async def _consume_control(
        self,
        request_iterator: AsyncIterator[control_pb2.NodeMessage],
        node_id: str,
        connection: NodeConnection,
    ) -> None:
        """Consume acknowledgements and status updates for one Control RPC."""
        async for message in request_iterator:
            coordinator_receive_ns: int = time.monotonic_ns()
            if not self.registry.is_current(node_id, connection):
                return
            message_type: str | None = message.WhichOneof("msg")
            if message_type == "ack":
                ack: control_pb2.CommandAck = message.ack
                if ack.command_id in connection.pending_commands:
                    connection.pending_commands.discard(ack.command_id)
                    self.health.apply_ack(node_id, ack)
                    print(
                        f"command ack: node={node_id} command_id={ack.command_id} "
                        f"state={ack.applied_state} error={ack.error or 'none'}",
                        flush=True,
                    )
            elif message_type == "status":
                recording_id: str = self.health.apply_status(node_id, message.status)
                self.data_streams.persist_live_observations(recording_id)
            elif message_type == "configure_ack":
                configure_ack: control_pb2.ConfigureAck = message.configure_ack
                if configure_ack.command_id in connection.pending_configurations:
                    connection.pending_configurations.discard(configure_ack.command_id)
                    self.health.apply_configuration(node_id, configure_ack.applied)
            elif message_type == "calibration":
                event: CalibrationEvent
                for event in self.health.apply_calibration(node_id, message.calibration):
                    self.on_calibration(replace(event, control_generation=connection.generation))
            elif message_type == "time_pong" and connection.time_sync is not None:
                connection.time_sync.handle_pong(message.time_pong, coordinator_receive_ns)

    def register_health_locked(self, connection: NodeConnection) -> None:
        """Create cross-component state for one generation under the health lock."""
        node_id: str = connection.hello.node_id
        self.clock_registry.clear_node(node_id)
        self.data_streams.reset_node(node_id)
        self.health.register_locked(connection)

    def _make_time_sync(self, connection: NodeConnection) -> TimeSyncSession:
        """Build the connection-owned synchronization session."""
        return TimeSyncSession(
            node_id=connection.hello.node_id,
            connection=connection,
            is_current=self.registry.is_current,
            on_update=self._publish_time_sync,
            on_error=self.health.record_node_error,
        )

    def _publish_time_sync(self, update: TimeSyncUpdate) -> None:
        """Publish one current-generation estimate to health, capture, and viewer."""
        if not self.registry.is_current(update.node_id, update.connection):
            return
        self.health.apply_sync(
            update.node_id,
            update.estimate,
            update.coordinator_receive_ns,
        )
        self.clock_registry.set_sync(update.node_id, update.estimate)
