"""Fan-out of RRD chunks to per-session bounded viewer queues."""

import queue
from _thread import LockType
from collections.abc import Callable, Generator
from threading import Event, Lock
from typing import Final

VIEWER_QUEUE_MAX_CHUNKS: Final[int] = 256
VIEWER_STALL_LIMIT: Final[int] = 100


class ChunkFanout:
    """Deliver chunks to bounded, drop-oldest queues for every viewer."""

    def __init__(self) -> None:
        """Create an empty fan-out."""
        self._lock: LockType = Lock()
        self._queues: dict[int, queue.Queue[bytes]] = {}
        self._stalls: dict[int, int] = {}
        self._next_id: int = 0

    def subscribe(self) -> tuple[int, queue.Queue[bytes]]:
        """Register and return one viewer id and bounded queue."""
        viewer_queue: queue.Queue[bytes] = queue.Queue(maxsize=VIEWER_QUEUE_MAX_CHUNKS)
        with self._lock:
            viewer_id: int = self._next_id
            self._next_id += 1
            self._queues[viewer_id] = viewer_queue
            self._stalls[viewer_id] = 0
        return viewer_id, viewer_queue

    def unsubscribe(self, viewer_id: int) -> None:
        """Remove one viewer, safely when already absent."""
        with self._lock:
            self._queues.pop(viewer_id, None)
            self._stalls.pop(viewer_id, None)

    def is_subscribed(self, viewer_id: int) -> bool:
        """Return whether a viewer remains registered."""
        with self._lock:
            return viewer_id in self._queues

    def subscriber_count(self) -> int:
        """Return the number of active viewer queues."""
        with self._lock:
            return len(self._queues)

    def publish(self, chunk: bytes) -> None:
        """Publish one chunk, dropping oldest data and evicting zombies."""
        dead_ids: list[int] = []
        # Every queue operation below is *_nowait, so holding the lock for
        # the whole pass is cheap and keeps _stalls consistent with _queues
        # (a concurrent unsubscribe otherwise gets its stall entry
        # resurrected and orphaned).
        with self._lock:
            for viewer_id, viewer_queue in self._queues.items():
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
    stop_event: Event | None = None,
) -> Generator[bytes, None, None]:
    """Yield chunks until the viewer closes, is evicted, or is stopped."""
    viewer_id: int
    viewer_queue: queue.Queue[bytes]
    viewer_id, viewer_queue = fanout.subscribe()
    try:
        if on_subscribed is not None:
            on_subscribed()
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            if not fanout.is_subscribed(viewer_id):
                return
            try:
                timeout_seconds: float = 0.05 if stop_event is not None else 1.0
                yield viewer_queue.get(timeout=timeout_seconds)
            except queue.Empty:
                continue
    finally:
        fanout.unsubscribe(viewer_id)
