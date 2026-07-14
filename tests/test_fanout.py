"""Tests for the viewer chunk fan-out."""

import queue
import threading
import time
from collections.abc import Generator

import pytest

from iphone_rerun.fanout import VIEWER_QUEUE_MAX_CHUNKS, VIEWER_STALL_LIMIT, ChunkFanout, stream_from


def _read_one_in_background(
    generator: Generator[bytes, None, None],
) -> tuple[threading.Thread, list[bytes]]:
    """Start the generator in a thread so it subscribes and blocks on get."""
    received: list[bytes] = []

    def run() -> None:
        received.append(next(generator))

    reader: threading.Thread = threading.Thread(target=run)
    reader.start()
    time.sleep(0.3)
    return reader, received


def test_publish_reaches_every_subscriber() -> None:
    fanout: ChunkFanout = ChunkFanout()
    _, first_queue = fanout.subscribe()
    _, second_queue = fanout.subscribe()
    fanout.publish(b"chunk")
    assert first_queue.get_nowait() == b"chunk"
    assert second_queue.get_nowait() == b"chunk"
    assert fanout.subscriber_count() == 2


def test_full_queue_drops_oldest_not_newest() -> None:
    fanout: ChunkFanout = ChunkFanout()
    _, viewer_queue = fanout.subscribe()
    for index in range(VIEWER_QUEUE_MAX_CHUNKS + 1):
        fanout.publish(str(index).encode())
    assert viewer_queue.qsize() == VIEWER_QUEUE_MAX_CHUNKS
    assert viewer_queue.get_nowait() == b"1"
    drained: list[bytes] = []
    while True:
        try:
            drained.append(viewer_queue.get_nowait())
        except queue.Empty:
            break
    assert drained[-1] == str(VIEWER_QUEUE_MAX_CHUNKS).encode()


def test_zombie_subscriber_is_evicted() -> None:
    fanout: ChunkFanout = ChunkFanout()
    zombie_id, _ = fanout.subscribe()
    for _ in range(VIEWER_QUEUE_MAX_CHUNKS + VIEWER_STALL_LIMIT + 2):
        fanout.publish(b"x")
    assert not fanout.is_subscribed(zombie_id)
    assert fanout.subscriber_count() == 0


def test_generator_close_unsubscribes() -> None:
    fanout: ChunkFanout = ChunkFanout()
    generator: Generator[bytes, None, None] = stream_from(fanout)
    reader, received = _read_one_in_background(generator)
    fanout.publish(b"live")
    reader.join(timeout=5.0)
    assert received == [b"live"]
    assert fanout.subscriber_count() == 1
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
    reader, received = _read_one_in_background(generator)
    fanout.publish(b"first")
    reader.join(timeout=5.0)
    assert received == [b"first"]
    # The single subscriber of a fresh fan-out has id 0; evicting it must
    # terminate the generator on its next resume.
    fanout.unsubscribe(0)
    with pytest.raises(StopIteration):
        next(generator)
