"""Thread-safe clock synchronization state and canonical sample mapping."""

from _thread import LockType
from collections.abc import Sequence
from dataclasses import dataclass, field
from threading import Lock
from typing import Final

import serde


TIME_SYNC_ASSUMED_DRIFT_PPM: Final[float] = 50.0
"""Uncertainty growth bound used when extrapolating clock estimates."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ClockSync:
    """One immutable node-to-coordinator affine clock mapping."""

    offset_ns: int = 0
    """Nanoseconds added to node source time to obtain coordinator time."""
    uncertainty_ns: int = 0
    """Estimated mapping uncertainty in nanoseconds."""
    drift_ppm: float = 0.0
    """Additive-offset slope applied around the coordinator anchor."""
    rtt_min_ms: float = 0.0
    """Winning minimum round-trip time in milliseconds."""
    samples: int = 0
    """Number of probe samples retained in the estimator window."""
    synchronized: bool = False
    """Whether a valid time-sync exchange established this mapping."""
    anchor_coordinator_ns: int = serde.field(default=0, skip=True)
    """Coordinator midpoint at which ``offset_ns`` was measured."""
    rtt_ns: int = serde.field(default=0, skip=True)
    """Winning minimum round-trip time in nanoseconds."""

    def coordinator_time_ns(self, node_time_ns: int) -> int:
        """Project one node timestamp into coordinator monotonic time."""
        node_projected_ns: int = node_time_ns + self.offset_ns
        drift_adjustment_ns: int = round(
            self.drift_ppm
            * 1e-6
            * (node_projected_ns - self.anchor_coordinator_ns)
        )
        return node_projected_ns + drift_adjustment_ns


@dataclass(frozen=True, slots=True)
class MappedTime:
    """One node timestamp projected into coordinator time."""

    coordinator_ns: int
    """Projected coordinator monotonic timestamp."""
    uncertainty_ns: int
    """Mapping uncertainty, including history extrapolation when applicable."""
    anchored: bool
    """Whether an arrival-derived anchor was used instead of clock sync."""
    sync: ClockSync | None = None
    """Synchronized value used for projection, if any."""


@dataclass(slots=True)
class ClockRegistry:
    """Store latest per-node clock mappings behind one lock."""

    _sync_by_node: dict[str, ClockSync] = field(default_factory=dict)
    """Latest immutable mapping keyed by node identifier."""
    _lock: LockType = field(default_factory=Lock)
    """Lock serializing synchronization state access."""
    generation: int = 0
    """Lock-free change counter read by sample-path mapping caches."""

    def set_sync(self, node_id: str, sync: ClockSync) -> None:
        """Store the latest clock mapping for ``node_id``."""
        with self._lock:
            self._sync_by_node[node_id] = sync
            self.generation += 1

    def sync(self, node_id: str) -> ClockSync | None:
        """Return the latest immutable mapping for ``node_id``, if known."""
        with self._lock:
            return self._sync_by_node.get(node_id)

    def clear_node(self, node_id: str) -> None:
        """Remove one node mapping before a fresh Control synchronization."""
        with self._lock:
            if self._sync_by_node.pop(node_id, None) is not None:
                self.generation += 1

    def clear(self) -> None:
        """Remove all stored node mappings."""
        with self._lock:
            if self._sync_by_node:
                self._sync_by_node.clear()
                self.generation += 1


@dataclass(slots=True)
class NodeClockMapper:
    """Map node samples with cached sync state or stable arrival anchors."""

    registry: ClockRegistry
    """Latest synchronized mappings shared with the coordinator."""
    _fallback_offset_ns_by_node: dict[str, int] = field(default_factory=dict)
    """Receive-derived offsets retained for nodes without synchronization."""
    _sync_cache_by_node: dict[str, ClockSync | None] = field(default_factory=dict)
    """Mappings refreshed only after the registry generation changes."""
    _registry_generation: int = -1
    """Last lock-free registry generation observed by the sample path."""

    def reset(self) -> None:
        """Discard recording-scoped anchors and cached synchronized mappings."""
        self._fallback_offset_ns_by_node.clear()
        self._sync_cache_by_node.clear()
        self._registry_generation = -1

    def map_sample(
        self,
        node_id: str,
        source_ns: int,
        receive_ns: int | None,
    ) -> MappedTime:
        """Project one sample using synchronized state or an arrival anchor.

        Raises:
            ValueError: If neither sync nor an established/received anchor exists.
        """
        generation: int = self.registry.generation
        if generation != self._registry_generation:
            self._sync_cache_by_node.clear()
            self._registry_generation = generation
        if node_id not in self._sync_cache_by_node:
            self._sync_cache_by_node[node_id] = self.registry.sync(node_id)
        sync: ClockSync | None = self._sync_cache_by_node[node_id]
        if sync is not None:
            return MappedTime(
                coordinator_ns=sync.coordinator_time_ns(source_ns),
                uncertainty_ns=sync.uncertainty_ns,
                anchored=False,
                sync=sync,
            )
        fallback_offset_ns: int | None = self._fallback_offset_ns_by_node.get(node_id)
        if fallback_offset_ns is None:
            if receive_ns is None:
                raise ValueError(f"node {node_id} has no clock or arrival anchor")
            fallback_offset_ns = receive_ns - source_ns
            self._fallback_offset_ns_by_node[node_id] = fallback_offset_ns
        return MappedTime(
            coordinator_ns=source_ns + fallback_offset_ns,
            uncertainty_ns=0,
            anchored=True,
        )

    @staticmethod
    def map_history_sample(
        source_ns: int,
        *,
        fallback_sync: ClockSync,
        history: Sequence[ClockSync],
    ) -> MappedTime:
        """Apply the affine history entry valid at one node timestamp."""
        if not history:
            return MappedTime(
                coordinator_ns=fallback_sync.coordinator_time_ns(source_ns),
                uncertainty_ns=fallback_sync.uncertainty_ns,
                anchored=not fallback_sync.synchronized,
            )
        entries: list[ClockSync] = sorted(
            history,
            key=lambda entry: entry.anchor_coordinator_ns,
        )
        valid_entries: list[ClockSync] = [
            entry
            for entry in entries
            if entry.anchor_coordinator_ns <= entry.coordinator_time_ns(source_ns)
        ]
        selected: ClockSync = valid_entries[-1] if valid_entries else entries[0]
        coordinator_ns: int = selected.coordinator_time_ns(source_ns)
        gap_ns: int = abs(coordinator_ns - selected.anchor_coordinator_ns)
        widened_uncertainty_ns: int = selected.uncertainty_ns + round(
            gap_ns * TIME_SYNC_ASSUMED_DRIFT_PPM / 1_000_000.0
        )
        return MappedTime(
            coordinator_ns=coordinator_ns,
            uncertainty_ns=widened_uncertainty_ns,
            anchored=False,
            sync=selected,
        )
