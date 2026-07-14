"""Minimal asyncio TCP server for ingesting protocol messages."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from iphone_rerun.protocol import FrameParser, Hello, ProtocolError, VideoSample


@dataclass(slots=True)
class IngestState:
    """Observable snapshot of the current ingest connection."""

    connected: bool = False
    """Whether a hello-authenticated client is currently connected."""
    device_id: str | None = None
    """Identifier of the current or most recently connected device."""
    hello: Hello | None = None
    """Most recent hello metadata."""
    sample_count: int = 0
    """Number of samples received on the current connection."""
    keyframe_count: int = 0
    """Number of keyframes received on the current connection."""
    last_sample_monotonic: float | None = None
    """Monotonic arrival time of the most recent sample."""
    last_error: str | None = None
    """Most recent protocol error, cleared by a valid reconnect."""

    def last_frame_age_seconds(self, now: float) -> float | None:
        """Return elapsed seconds since the latest sample.

        Args:
            now: Current time from the monotonic clock.

        Returns:
            Elapsed seconds, or None when no sample has arrived.
        """
        if self.last_sample_monotonic is None:
            return None
        return now - self.last_sample_monotonic


class IngestServer:
    """Single-active-client asyncio server for protocol v1 ingest."""

    def __init__(
        self,
        host: str,
        port: int,
        on_sample: Callable[[VideoSample], None],
        on_hello: Callable[[Hello], None] | None = None,
    ) -> None:
        """Configure an ingest server.

        Args:
            host: Interface on which to listen.
            port: TCP port, or zero to request an ephemeral port.
            on_sample: Synchronous callback invoked for every accepted sample.
            on_hello: Synchronous callback invoked when a client becomes the
                active stream, i.e. at the start of every capture session.
        """
        self._host: str = host
        self._requested_port: int = port
        self._on_sample: Callable[[VideoSample], None] = on_sample
        self._on_hello: Callable[[Hello], None] | None = on_hello
        self._state: IngestState = IngestState()
        self._server: asyncio.Server | None = None
        self._active_writer: asyncio.StreamWriter | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    @property
    def state(self) -> IngestState:
        """Return a detached snapshot of current ingest state."""
        return replace(self._state)

    @property
    def port(self) -> int:
        """Return the bound TCP port.

        Raises:
            RuntimeError: If the server has not been started.
        """
        if self._server is None or not self._server.sockets:
            raise RuntimeError("ingest server is not started")
        socket_name: tuple[str, int] = self._server.sockets[0].getsockname()[:2]
        return socket_name[1]

    async def start(self) -> None:
        """Start listening for TCP clients.

        Raises:
            RuntimeError: If the server is already running.
        """
        if self._server is not None:
            raise RuntimeError("ingest server is already started")
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self._host,
            port=self._requested_port,
        )

    async def stop(self) -> None:
        """Close the listener and all currently connected clients."""
        server: asyncio.Server | None = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        writers: tuple[asyncio.StreamWriter, ...] = tuple(self._writers)
        writer: asyncio.StreamWriter
        for writer in writers:
            writer.close()
        for writer in writers:
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
        self._active_writer = None
        self._state.connected = False

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Parse and dispatch all frames from one TCP connection.

        Args:
            reader: Async byte stream from the client.
            writer: Async byte stream to the client.
        """
        parser: FrameParser = FrameParser()
        hello: Hello | None = None
        self._writers.add(writer)
        try:
            data: bytes = await reader.read(64 * 1024)
            while data:
                messages: list[Hello | VideoSample] = parser.feed(data)
                message: Hello | VideoSample
                for message in messages:
                    if isinstance(message, Hello):
                        if hello is not None:
                            raise ProtocolError("connection sent more than one hello")
                        hello = message
                        self._activate_connection(writer, message)
                    else:
                        if hello is None:
                            raise ProtocolError("video_sample received before hello")
                        if writer is not self._active_writer:
                            return
                        if message.device_id != hello.device_id:
                            raise ProtocolError("video_sample device_id does not match hello")
                        self._on_sample(message)
                        self._state.sample_count += 1
                        if message.keyframe:
                            self._state.keyframe_count += 1
                        self._state.last_sample_monotonic = time.monotonic()
                data = await reader.read(64 * 1024)
        except ProtocolError as error:
            self._state.last_error = str(error)
        except (ConnectionError, OSError):
            # Abrupt client death (app terminated, network drop) is a normal
            # disconnect, not an error worth surfacing.
            pass
        finally:
            self._writers.discard(writer)
            if writer is self._active_writer:
                self._active_writer = None
                self._state.connected = False
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    def _activate_connection(self, writer: asyncio.StreamWriter, hello: Hello) -> None:
        """Make a hello-authenticated client the sole active stream.

        Args:
            writer: Stream belonging to the newly authenticated client.
            hello: Validated hello received from that client.
        """
        previous_writer: asyncio.StreamWriter | None = self._active_writer
        self._active_writer = writer
        if previous_writer is not None and previous_writer is not writer:
            previous_writer.close()
        self._state = IngestState(
            connected=True,
            device_id=hello.device_id,
            hello=hello,
        )
        if self._on_hello is not None:
            self._on_hello(hello)
