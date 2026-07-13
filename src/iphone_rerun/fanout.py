"""Fan-out of RRD chunks to per-session bounded viewer queues."""

import queue
from _thread import LockType
from collections.abc import Callable, Generator
from threading import Lock
from typing import Final

VIEWER_QUEUE_MAX_CHUNKS: Final[int] = 256
"""Bound on buffered chunks per browser session (~25 s of drains)."""

VIEWER_STALL_LIMIT: Final[int] = 100
"""Consecutive full-queue publishes (~10 s) before a session is evicted."""


class ChunkFanout:
    """Delivers each published chunk to every subscribed viewer queue.

    Queues are bounded and drop-oldest, so slow consumers see recent data
    rather than an ever-staler backlog. A consumer whose queue is full on
    many consecutive publishes is a zombie (its generator stopped draining
    without unsubscribing) and gets evicted, which ends its generator.
    """

    def __init__(self) -> None:
        """Create an empty fan-out."""
        self._lock: LockType = Lock()
        self._queues: dict[int, queue.Queue[bytes]] = {}
        self._stalls: dict[int, int] = {}
        self._next_id: int = 0

    def subscribe(self) -> tuple[int, "queue.Queue[bytes]"]:
        """Register one consumer.

        Returns:
            Subscriber id and its bounded chunk queue.
        """
        viewer_queue: queue.Queue[bytes] = queue.Queue(maxsize=VIEWER_QUEUE_MAX_CHUNKS)
        with self._lock:
            viewer_id: int = self._next_id
            self._next_id += 1
            self._queues[viewer_id] = viewer_queue
            self._stalls[viewer_id] = 0
        return viewer_id, viewer_queue

    def unsubscribe(self, viewer_id: int) -> None:
        """Remove one consumer; safe to call twice.

        Args:
            viewer_id: Subscriber to remove.
        """
        with self._lock:
            self._queues.pop(viewer_id, None)
            self._stalls.pop(viewer_id, None)

    def is_subscribed(self, viewer_id: int) -> bool:
        """Report whether a subscriber is still registered.

        Args:
            viewer_id: Subscriber to check.

        Returns:
            True while the subscriber has not been evicted or removed.
        """
        with self._lock:
            return viewer_id in self._queues

    def subscriber_count(self) -> int:
        """Return the number of registered consumers."""
        with self._lock:
            return len(self._queues)

    def publish(self, chunk: bytes) -> None:
        """Deliver one chunk to every consumer, evicting zombies.

        Args:
            chunk: Serialized RRD bytes shared (by reference) across queues.
        """
        with self._lock:
            subscribers: list[tuple[int, queue.Queue[bytes]]] = list(self._queues.items())
        dead_ids: list[int] = []
        for viewer_id, viewer_queue in subscribers:
            try:
                viewer_queue.put_nowait(chunk)
                self._stalls[viewer_id] = 0
            except queue.Full:
                stalls: int = self._stalls.get(viewer_id, 0) + 1
                self._stalls[viewer_id] = stalls
                try:
                    viewer_queue.get_nowait()
                    viewer_queue.put_nowait(chunk)
                except (queue.Empty, queue.Full):
                    pass
                if stalls > VIEWER_STALL_LIMIT:
                    dead_ids.append(viewer_id)
        for viewer_id in dead_ids:
            self.unsubscribe(viewer_id)


def stream_from(
    fanout: ChunkFanout,
    on_subscribed: Callable[[], None] | None = None,
) -> Generator[bytes, None, None]:
    """Yield chunks for one consumer until it is closed or evicted.

    Unsubscribes in a finally block so a generator closed by its framework
    (browser disconnect) never leaves its queue registered.

    Args:
        fanout: Fan-out to consume from.
        on_subscribed: Runs after the queue is registered, so anything it
            causes to be published is guaranteed to reach this consumer.

    Yields:
        Non-empty serialized RRD chunks.
    """
    viewer_id: int
    viewer_queue: queue.Queue[bytes]
    viewer_id, viewer_queue = fanout.subscribe()
    try:
        if on_subscribed is not None:
            on_subscribed()
        while True:
            if not fanout.is_subscribed(viewer_id):
                return
            try:
                yield viewer_queue.get(timeout=1.0)
            except queue.Empty:
                continue
    finally:
        fanout.unsubscribe(viewer_id)
