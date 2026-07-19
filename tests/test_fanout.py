"""Tests for bounded multi-viewer chunk fan-out."""

import queue
import threading
import time
from collections.abc import Generator

import pytest

from iphone_rerun.fanout import (
    VIEWER_QUEUE_MAX_CHUNKS,
    VIEWER_STALL_LIMIT,
    ChunkFanout,
    stream_from,
)


def read_one_in_background(
    generator: Generator[bytes, None, None],
) -> tuple[threading.Thread, list[bytes]]:
    """Subscribe and block a reader thread until one chunk arrives."""
    received: list[bytes] = []

    def run() -> None:
        received.append(next(generator))

    reader: threading.Thread = threading.Thread(target=run)
    reader.start()
    time.sleep(0.05)
    return reader, received


def test_publish_reaches_every_subscriber() -> None:
    fanout: ChunkFanout = ChunkFanout()
    _, first = fanout.subscribe()
    _, second = fanout.subscribe()
    fanout.publish(b"chunk")
    assert first.get_nowait() == b"chunk"
    assert second.get_nowait() == b"chunk"


def test_full_queue_drops_oldest_not_newest() -> None:
    fanout: ChunkFanout = ChunkFanout()
    _, viewer_queue = fanout.subscribe()
    for index in range(VIEWER_QUEUE_MAX_CHUNKS + 1):
        fanout.publish(str(index).encode())
    assert viewer_queue.get_nowait() == b"1"


def test_zombie_subscriber_is_evicted() -> None:
    fanout: ChunkFanout = ChunkFanout()
    viewer_id, _ = fanout.subscribe()
    for _ in range(VIEWER_QUEUE_MAX_CHUNKS + VIEWER_STALL_LIMIT + 2):
        fanout.publish(b"x")
    assert not fanout.is_subscribed(viewer_id)
    assert fanout.subscriber_count() == 0


def test_generator_close_unsubscribes() -> None:
    fanout: ChunkFanout = ChunkFanout()
    generator: Generator[bytes, None, None] = stream_from(fanout)
    reader, received = read_one_in_background(generator)
    fanout.publish(b"live")
    reader.join(timeout=5.0)
    assert received == [b"live"]
    generator.close()
    assert fanout.subscriber_count() == 0


def test_on_subscribed_runs_after_registration() -> None:
    fanout: ChunkFanout = ChunkFanout()
    generator: Generator[bytes, None, None] = stream_from(
        fanout, on_subscribed=lambda: fanout.publish(b"replayed")
    )
    assert next(generator) == b"replayed"
    generator.close()


def test_evicted_generator_terminates() -> None:
    fanout: ChunkFanout = ChunkFanout()
    generator: Generator[bytes, None, None] = stream_from(fanout)
    reader, received = read_one_in_background(generator)
    fanout.publish(b"first")
    reader.join(timeout=5.0)
    assert received == [b"first"]
    fanout.unsubscribe(0)
    with pytest.raises(StopIteration):
        next(generator)


def test_idle_stream_terminates_promptly_when_stopped() -> None:
    """An idle subscriber observes runtime shutdown without waiting for a chunk."""
    fanout: ChunkFanout = ChunkFanout()
    stop_event: threading.Event = threading.Event()
    generator: Generator[bytes, None, None] = stream_from(fanout, stop_event=stop_event)
    stopped: list[bool] = []

    def run() -> None:
        with pytest.raises(StopIteration):
            next(generator)
        stopped.append(True)

    reader: threading.Thread = threading.Thread(target=run)
    reader.start()
    time.sleep(0.05)
    stop_event.set()
    reader.join(timeout=0.25)

    assert stopped == [True]
    assert fanout.subscriber_count() == 0
