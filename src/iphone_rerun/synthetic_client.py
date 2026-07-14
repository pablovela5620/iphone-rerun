"""Synthetic V1 gRPC sensor node for lifecycle and soak testing."""

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any, Final

import grpc
import tyro

from iphone_rerun.server import DEFAULT_COORDINATOR_PORT
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples
from iphone_rerun.v1 import common_pb2, control_pb2, service_pb2_grpc, video_pb2

NODE_ID: Final[str] = "synthetic-cam"
STREAM_ID: Final[str] = "video/synthetic"


class SyntheticNode:
    """Importable synthetic sensor implementing the complete V1 lifecycle."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_COORDINATOR_PORT,
        loop_count: int = 1,
        fps: int = 30,
        reconnect: int = 0,
        samples: list[SyntheticSample] | None = None,
    ) -> None:
        """Configure an unstarted node.

        Args:
            host: Coordinator host.
            port: Coordinator gRPC port.
            loop_count: Number of generated-sequence repetitions per START.
            fps: Generation and send pacing rate.
            reconnect: Automatic disconnect/reconnect cycles after a completed send.
            samples: Optional pre-generated sequence for fast integration tests.

        Raises:
            ValueError: If counts or frame rate are invalid.
        """
        if loop_count <= 0 or fps <= 0 or reconnect < 0:
            raise ValueError("loop_count and fps must be positive; reconnect must be nonnegative")
        self.host: str = host
        self.port: int = port
        self.loop_count: int = loop_count
        self.fps: int = fps
        self.reconnect: int = reconnect
        self.samples: list[SyntheticSample] = samples or generate_h264_samples(fps=fps)
        self.session_id: str = ""
        self.stream_epoch: int = 0
        self.sent_count: int = 0
        self.ack_history: list[tuple[int, int, str]] = []
        self.max_active_senders: int = 0
        self._active_senders: int = 0
        self._sender_task: asyncio.Task[None] | None = None
        self._run_task: asyncio.Task[None] | None = None
        self._closing: asyncio.Event = asyncio.Event()
        self._ready: asyncio.Event = asyncio.Event()
        self._channel: grpc.aio.Channel | None = None
        self._request_queue: asyncio.Queue[control_pb2.NodeMessage | None] | None = None
        self._completed_connections: int = 0

    async def start(self) -> None:
        """Start the node in a background task."""
        if self._run_task is not None:
            raise RuntimeError("synthetic node is already started")
        self._run_task = asyncio.create_task(self.run())
        await self.wait_ready()

    async def wait_ready(self, timeout: float = 10.0) -> None:
        """Wait until a Welcome is received.

        Args:
            timeout: Maximum wait in seconds.
        """
        await asyncio.wait_for(self._ready.wait(), timeout=timeout)

    async def close(self) -> None:
        """Disconnect and stop every node task."""
        self._closing.set()
        await self._stop_sender()
        channel: grpc.aio.Channel | None = self._channel
        if channel is not None:
            await channel.close()
        run_task: asyncio.Task[None] | None = self._run_task
        if run_task is not None:
            await asyncio.gather(run_task, return_exceptions=True)
            self._run_task = None

    async def run(self) -> None:
        """Connect and remain available for coordinator commands."""
        connection_index: int = 0
        while not self._closing.is_set():
            self._ready.clear()
            try:
                await self._run_connection(connection_index)
            except (grpc.aio.AioRpcError, asyncio.CancelledError):
                if self._closing.is_set():
                    return
            connection_index += 1
            self._completed_connections = connection_index
            if connection_index > self.reconnect:
                await self._closing.wait()
                return

    async def _run_connection(self, connection_index: int) -> None:
        """Operate one gRPC channel and Control stream."""
        channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"{self.host}:{self.port}")
        self._channel = channel
        request_queue: asyncio.Queue[control_pb2.NodeMessage | None] = asyncio.Queue()
        self._request_queue = request_queue
        await request_queue.put(
            control_pb2.NodeMessage(
                hello=control_pb2.NodeHello(
                    protocol_version=control_pb2.PROTOCOL_VERSION_1,
                    node_id=NODE_ID,
                    model="synthetic",
                    camera="pattern",
                )
            )
        )
        stub: service_pb2_grpc.CoordinatorServiceStub = service_pb2_grpc.CoordinatorServiceStub(channel)
        call: Any = stub.Control(self._control_requests(request_queue))
        try:
            async for response in call:
                response_type: str | None = response.WhichOneof("msg")
                if response_type == "welcome":
                    self.session_id = response.welcome.session_id
                    self._ready.set()
                    await self._send_status(control_pb2.NODE_STATE_READY)
                elif response_type == "command":
                    await self._handle_command(response.command, stub, connection_index)
        finally:
            await self._stop_sender()
            await request_queue.put(None)
            await channel.close()
            if self._channel is channel:
                self._channel = None

    async def _control_requests(
        self, request_queue: asyncio.Queue[control_pb2.NodeMessage | None]
    ) -> AsyncIterator[control_pb2.NodeMessage]:
        """Yield reliable node messages to the Control RPC."""
        while True:
            message: control_pb2.NodeMessage | None = await request_queue.get()
            if message is None:
                return
            yield message

    async def _handle_command(
        self,
        command: control_pb2.Command,
        stub: service_pb2_grpc.CoordinatorServiceStub,
        connection_index: int,
    ) -> None:
        """Apply and acknowledge an idempotent START or STOP."""
        if command.type == control_pb2.COMMAND_TYPE_START:
            if self._sender_task is None or self._sender_task.done():
                self.stream_epoch += 1
                self._sender_task = asyncio.create_task(
                    self._stream_video(stub, connection_index)
                )
            applied_state: int = control_pb2.NODE_STATE_STREAMING
        elif command.type == control_pb2.COMMAND_TYPE_STOP:
            await self._stop_sender()
            applied_state = control_pb2.NODE_STATE_READY
        else:
            applied_state = control_pb2.NODE_STATE_ERROR
        self.ack_history.append((command.type, applied_state, command.command_id))
        await self._send_node_message(
            control_pb2.NodeMessage(
                ack=control_pb2.CommandAck(
                    command_id=command.command_id,
                    applied_state=applied_state,
                    error="" if applied_state != control_pb2.NODE_STATE_ERROR else "unsupported command",
                )
            )
        )
        await self._send_status(applied_state)

    async def _send_status(self, state: int) -> None:
        """Send a current node health snapshot."""
        await self._send_node_message(
            control_pb2.NodeMessage(
                status=control_pb2.NodeStatus(
                    state=state,
                    stream_epoch=self.stream_epoch,
                    last_sequence=self.sent_count,
                    local_drops=0,
                    last_capture_to_send_ns=0,
                    last_error="",
                )
            )
        )

    async def _send_node_message(self, message: control_pb2.NodeMessage) -> None:
        """Queue one message on the active reliable Control stream."""
        request_queue: asyncio.Queue[control_pb2.NodeMessage | None] | None = self._request_queue
        if request_queue is not None:
            await request_queue.put(message)

    async def _stop_sender(self) -> None:
        """Cancel the sole active sample sender, if any."""
        sender_task: asyncio.Task[None] | None = self._sender_task
        self._sender_task = None
        if sender_task is not None and not sender_task.done():
            sender_task.cancel()
        if sender_task is not None:
            await asyncio.gather(sender_task, return_exceptions=True)

    async def _stream_video(
        self,
        stub: service_pb2_grpc.CoordinatorServiceStub,
        connection_index: int,
    ) -> None:
        """Pace one epoch through the typed client-streaming RPC."""
        self._active_senders += 1
        self.max_active_senders = max(self.max_active_senders, self._active_senders)
        epoch: int = self.stream_epoch

        async def paced_samples() -> AsyncIterator[video_pb2.VideoSample]:
            sequence: int = 0
            started_at: float = time.monotonic()
            for _loop_index in range(self.loop_count):
                sample: SyntheticSample
                for sample in self.samples:
                    sequence += 1
                    target: float = started_at + (sequence - 1) / self.fps
                    delay: float = target - time.monotonic()
                    if delay > 0.0:
                        await asyncio.sleep(delay)
                    source_timestamp_ns: int = time.monotonic_ns()
                    send_timestamp_ns: int = time.monotonic_ns()
                    self.sent_count = sequence
                    yield video_pb2.VideoSample(
                        identity=common_pb2.SampleIdentity(
                            node_id=NODE_ID,
                            stream_id=STREAM_ID,
                            session_id=self.session_id,
                            stream_epoch=epoch,
                            sequence=sequence,
                            capture_id=sequence,
                            source_timestamp_ns=source_timestamp_ns,
                            clock_domain_id="python_monotonic",
                        ),
                        keyframe=sample.keyframe,
                        codec_config_id=1,
                        send_timestamp_ns=send_timestamp_ns,
                        payload=sample.data,
                    )

        try:
            await stub.StreamVideo(paced_samples())
            if connection_index < self.reconnect and not self._closing.is_set():
                channel: grpc.aio.Channel | None = self._channel
                if channel is not None:
                    await channel.close()
        finally:
            self._active_senders -= 1


async def _run_cli_node(
    host: str,
    port: int,
    loop_count: int,
    fps: int,
    reconnect: int,
) -> None:
    """Run one CLI node until interrupted."""
    node: SyntheticNode = SyntheticNode(
        host=host,
        port=port,
        loop_count=loop_count,
        fps=fps,
        reconnect=reconnect,
    )
    print(f"Connecting synthetic node to {host}:{port}", flush=True)
    try:
        await node.run()
    finally:
        await node.close()


def main(
    host: str = "127.0.0.1",
    port: int = DEFAULT_COORDINATOR_PORT,
    loop_count: int = 1,
    fps: int = 30,
    reconnect: int = 0,
) -> None:
    """Run the synthetic gRPC node from the command line."""
    asyncio.run(_run_cli_node(host, port, loop_count, fps, reconnect))


if __name__ == "__main__":
    tyro.cli(main)
