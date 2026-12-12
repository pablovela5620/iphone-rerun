"""Thread-safe clock synchronization state and sample mapping."""

from _thread import LockType
from collections.abc import Sequence
from dataclasses import dataclass, field
from threading import Lock
from typing import Final

import serde

TIME_SYNC_ASSUMED_DRIFT_PPM: Final[float] = 50.0


@serde.serde
@dataclass(frozen=True, slots=True)
class ClockSync:
    offset_ns: int = 0
    uncertainty_ns: int = 0
    drift_ppm: float = 0.0
    rtt_min_ms: float = 0.0
    samples: int = 0
    synchronized: bool = False
    anchor_coordinator_ns: int = serde.field(default=0, skip=True)
    rtt_ns: int = serde.field(default=0, skip=True)

    def coordinator_time_ns(self, node_time_ns: int) -> int:
        p: int = node_time_ns + self.offset_ns
        return p + round(self.drift_ppm * 1e-6 * (p - self.anchor_coordinator_ns))


@dataclass(frozen=True, slots=True)
class MappedTime:
    coordinator_ns: int
    uncertainty_ns: int
    anchored: bool
    sync: ClockSync | None = None


@dataclass(slots=True)
class ClockRegistry:
    _sync: dict[str, ClockSync] = field(default_factory=dict)
    _lock: LockType = field(default_factory=Lock)
    generation: int = 0

    def set_sync(self, node_id: str, sync: ClockSync) -> None:
        with self._lock:
            self._sync[node_id] = sync
            self.generation += 1

    def sync(self, node_id: str) -> ClockSync | None:
        with self._lock:
            return self._sync.get(node_id)

    def clear_node(self, node_id: str) -> None:
        with self._lock:
            if self._sync.pop(node_id, None) is not None:
                self.generation += 1

    def clear(self) -> None:
        with self._lock:
            if self._sync:
                self._sync.clear()
                self.generation += 1


@dataclass(slots=True)
class NodeClockMapper:
    registry: ClockRegistry
    _fallback: dict[str, int] = field(default_factory=dict)
    _cache: dict[str, ClockSync | None] = field(default_factory=dict)
    _gen: int = -1

    def reset(self) -> None:
        self._fallback.clear(); self._cache.clear(); self._gen = -1

    def map_sample(self, node_id: str, source_ns: int, receive_ns: int | None) -> MappedTime:
        if (gen := self.registry.generation) != self._gen:
            self._cache.clear(); self._gen = gen
        if node_id not in self._cache:
            self._cache[node_id] = self.registry.sync(node_id)
        if (sync := self._cache[node_id]) is not None:
            return MappedTime(sync.coordinator_time_ns(source_ns), sync.uncertainty_ns, False, sync)
        if (offset := self._fallback.get(node_id)) is None:
            if receive_ns is None:
                raise ValueError(f"node {node_id} has no clock or arrival anchor")
            self._fallback[node_id] = offset = receive_ns - source_ns
        return MappedTime(source_ns + offset, 0, True)

    @staticmethod
    def map_history_sample(source_ns: int, *, fallback_sync: ClockSync, history: Sequence[ClockSync]) -> MappedTime:
        if not history:
            return MappedTime(fallback_sync.coordinator_time_ns(source_ns), fallback_sync.uncertainty_ns, not fallback_sync.synchronized)
        entries: list[ClockSync] = sorted(history, key=lambda e: e.anchor_coordinator_ns)
        valid: list[ClockSync] = [e for e in entries if e.anchor_coordinator_ns <= e.coordinator_time_ns(source_ns)]
        sel: ClockSync = valid[-1] if valid else entries[0]
        t_ns: int = sel.coordinator_time_ns(source_ns)
        return MappedTime(t_ns, sel.uncertainty_ns + round(abs(t_ns - sel.anchor_coordinator_ns) * TIME_SYNC_ASSUMED_DRIFT_PPM / 1e6), False, sel)
