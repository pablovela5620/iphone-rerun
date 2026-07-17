"""Disposable queue for admitted live-logging events."""

from collections import OrderedDict, deque
from dataclasses import dataclass
from threading import Condition
from time import monotonic
from typing import TypeAlias

from iphone_rerun.samples import (
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)

WorldKey: TypeAlias = tuple[str, int]
RerunLogEvent: TypeAlias = (
    CalibrationEvent
    | VideoSampleEvent
    | PoseSampleEvent
    | ImuSampleEvent
    | DepthSampleEvent
    | ConfidenceSampleEvent
)


@dataclass(frozen=True, slots=True)
class LoggingEnvelope:
    """Immutable logging context captured when the coordinator admits an event."""

    event: RerunLogEvent
    """Accepted typed sample."""
    camera: str
    """Camera mode active at admission time."""
    control_generation: int
    """Control-connection generation active at admission time."""
    recording_generation: int
    """Viewer-recording generation active when the sample entered the queue."""


class DisposableEventQueue:
    """Bounded live-logging queue that preferentially evicts old images."""

    def __init__(self, capacity: int) -> None:
        """Create an empty queue with a positive fixed capacity."""
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._capacity: int = capacity
        self._events: deque[LoggingEnvelope] = deque()
        self._latest_pose_by_world: OrderedDict[WorldKey, LoggingEnvelope] = OrderedDict()
        self._condition: Condition = Condition()
        self._dropped_events: int = 0

    @property
    def dropped_events(self) -> int:
        """Return the number of events discarded under saturation."""
        with self._condition:
            return self._dropped_events

    def put(self, envelope: LoggingEnvelope) -> bool:
        """Enqueue without blocking, evicting the oldest image if necessary."""
        with self._condition:
            if isinstance(envelope.event, CalibrationEvent):
                self._events.append(envelope)
                self._condition.notify()
                return True
            if isinstance(envelope.event, PoseSampleEvent):
                stale_worlds: list[WorldKey] = [
                    key
                    for key in self._latest_pose_by_world
                    if key[0] == envelope.event.node_id and key[1] != envelope.event.stream_epoch
                ]
                for stale_world in stale_worlds:
                    del self._latest_pose_by_world[stale_world]
                    self._dropped_events += 1
                world_key: WorldKey = (envelope.event.node_id, envelope.event.stream_epoch)
                if world_key in self._latest_pose_by_world:
                    self._dropped_events += 1
                self._latest_pose_by_world[world_key] = envelope
                self._latest_pose_by_world.move_to_end(world_key)
                self._condition.notify()
                return True
            if len(self._events) >= self._capacity:
                image_index: int | None = next(
                    (
                        index
                        for index, queued in enumerate(self._events)
                        if isinstance(queued.event, (VideoSampleEvent, DepthSampleEvent, ConfidenceSampleEvent))
                    ),
                    None,
                )
                if image_index is None:
                    self._dropped_events += 1
                    return False
                del self._events[image_index]
                self._dropped_events += 1
            self._events.append(envelope)
            self._condition.notify()
            return True

    def get(self, timeout: float) -> LoggingEnvelope | None:
        """Return the next event, or None after the timeout expires."""
        deadline: float = monotonic() + timeout
        with self._condition:
            while not self._events and not self._latest_pose_by_world:
                remaining: float = deadline - monotonic()
                if remaining <= 0.0:
                    return None
                self._condition.wait(timeout=remaining)
            if self._latest_pose_by_world:
                pose_item: tuple[WorldKey, LoggingEnvelope] = self._latest_pose_by_world.popitem(last=False)
                return pose_item[1]
            return self._events.popleft()

    def discard_all(self) -> int:
        """Discard all queued events and return their count."""
        with self._condition:
            discarded: int = len(self._events) + len(self._latest_pose_by_world)
            self._events.clear()
            self._latest_pose_by_world.clear()
            self._dropped_events += discarded
            return discarded
