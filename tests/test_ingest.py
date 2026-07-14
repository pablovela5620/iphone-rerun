"""Integration tests for the asyncio TCP ingest server."""

import asyncio
import struct
from collections.abc import Callable

from iphone_rerun.ingest import IngestServer, IngestState
from iphone_rerun.protocol import VideoSample, encode_hello, encode_video_sample


async def _wait_for(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    """Wait until a synchronous condition becomes true.

    Args:
        predicate: Condition polled on the event loop.
        timeout: Maximum wait duration in seconds.
    """
    async def wait_loop() -> None:
        """Poll without blocking other socket tasks."""
        while not predicate():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(wait_loop(), timeout=timeout)


def test_ingest_server_accepts_hello_and_video_samples() -> None:
    """A localhost client updates state and invokes the sample callback."""
    async def scenario() -> None:
        """Run the socket interaction in a dedicated event loop."""
        samples: list[VideoSample] = []
        server: IngestServer = IngestServer("127.0.0.1", 0, samples.append)
        await server.start()
        reader: asyncio.StreamReader
        writer: asyncio.StreamWriter
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        sample_count: int = 3
        wire_bytes: bytes = encode_hello(
            "phone-1", model="iPhone 17 Pro", camera="back-wide"
        )
        index: int
        for index in range(sample_count):
            wire_bytes += encode_video_sample(
                "phone-1",
                pts_ns=index * 1_000,
                keyframe=index == 0,
                payload=f"frame-{index}".encode(),
            )
        writer.write(wire_bytes)
        await writer.drain()
        await _wait_for(lambda: len(samples) == sample_count)

        state: IngestState = server.state
        assert state.connected is True
        assert state.device_id == "phone-1"
        assert state.hello is not None
        assert state.hello.model == "iPhone 17 Pro"
        assert state.sample_count == 3
        assert state.keyframe_count == 1
        assert state.last_sample_monotonic is not None
        assert state.last_frame_age_seconds(state.last_sample_monotonic) == 0.0
        assert state.last_error is None
        assert samples[-1].payload == b"frame-2"

        writer.close()
        await writer.wait_closed()
        await server.stop()

    asyncio.run(scenario())


def test_newest_hello_connection_wins() -> None:
    """A newly authenticated stream closes and replaces the older stream."""
    async def scenario() -> None:
        """Connect two clients and prove only the newest remains active."""
        samples: list[VideoSample] = []
        server: IngestServer = IngestServer("127.0.0.1", 0, samples.append)
        await server.start()
        old_reader: asyncio.StreamReader
        old_writer: asyncio.StreamWriter
        old_reader, old_writer = await asyncio.open_connection(
            "127.0.0.1", server.port
        )
        old_writer.write(encode_hello("old-phone"))
        await old_writer.drain()
        await _wait_for(lambda: server.state.device_id == "old-phone")

        new_reader: asyncio.StreamReader
        new_writer: asyncio.StreamWriter
        new_reader, new_writer = await asyncio.open_connection(
            "127.0.0.1", server.port
        )
        new_writer.write(
            encode_hello("new-phone")
            + encode_video_sample("new-phone", 10, True, b"newest")
        )
        await new_writer.drain()
        await _wait_for(lambda: len(samples) == 1)

        old_eof: bytes = await asyncio.wait_for(old_reader.read(), timeout=1.0)
        state: IngestState = server.state
        assert old_eof == b""
        assert state.connected is True
        assert state.device_id == "new-phone"
        assert state.sample_count == 1
        assert samples == [VideoSample("new-phone", 10, True, b"newest")]

        old_writer.close()
        new_writer.close()
        await old_writer.wait_closed()
        await new_writer.wait_closed()
        await server.stop()
        del new_reader

    asyncio.run(scenario())


def test_server_survives_malformed_client_and_accepts_reconnect() -> None:
    """A protocol error closes one client without stopping the listener."""
    async def scenario() -> None:
        """Send malformed JSON, then reconnect with a valid stream."""
        samples: list[VideoSample] = []
        server: IngestServer = IngestServer("127.0.0.1", 0, samples.append)
        await server.start()
        bad_reader: asyncio.StreamReader
        bad_writer: asyncio.StreamWriter
        bad_reader, bad_writer = await asyncio.open_connection(
            "127.0.0.1", server.port
        )
        malformed: bytes = struct.pack(">I", 1) + b"{" + struct.pack(">I", 0)
        bad_writer.write(malformed)
        await bad_writer.drain()
        bad_eof: bytes = await asyncio.wait_for(bad_reader.read(), timeout=1.0)

        assert bad_eof == b""
        assert server.state.last_error is not None
        assert "malformed JSON" in server.state.last_error

        good_reader: asyncio.StreamReader
        good_writer: asyncio.StreamWriter
        good_reader, good_writer = await asyncio.open_connection(
            "127.0.0.1", server.port
        )
        good_writer.write(
            encode_hello("phone-1")
            + encode_video_sample("phone-1", 99, False, b"reconnected")
        )
        await good_writer.drain()
        await _wait_for(lambda: len(samples) == 1)

        state: IngestState = server.state
        assert state.connected is True
        assert state.device_id == "phone-1"
        assert state.sample_count == 1
        assert state.last_error is None
        assert samples[0].payload == b"reconnected"

        bad_writer.close()
        good_writer.close()
        await bad_writer.wait_closed()
        await good_writer.wait_closed()
        await server.stop()
        del good_reader

    asyncio.run(scenario())

def test_on_hello_fires_once_per_capture_session() -> None:
    """Every hello-activated connection triggers the session callback."""
    async def scenario() -> None:
        """Connect two clients in turn and count session starts."""
        samples: list[VideoSample] = []
        hello_device_ids: list[str] = []
        server: IngestServer = IngestServer(
            "127.0.0.1",
            0,
            samples.append,
            on_hello=lambda hello: hello_device_ids.append(hello.device_id),
        )
        await server.start()
        for connection_index in range(2):
            writer: asyncio.StreamWriter
            _, writer = await asyncio.open_connection("127.0.0.1", server.port)
            writer.write(
                encode_hello(
                    f"phone-{connection_index}", model="iPhone", camera="back-wide"
                )
            )
            await writer.drain()
            await _wait_for(
                lambda: len(hello_device_ids) == connection_index + 1
            )
            writer.close()
            await writer.wait_closed()

        assert hello_device_ids == ["phone-0", "phone-1"]
        await server.stop()

    asyncio.run(scenario())
