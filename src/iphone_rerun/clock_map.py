"""Thread-safe clock synchronization state shared with viewer logging."""

from _thread import LockType
from dataclasses import dataclass, field
from threading import Lock


@dataclass(frozen=True, slots=True)
class ClockSync:
    """Latest coordinator clock mapping for one node."""

    offset_ns: int
    """Nanoseconds added to node source time to obtain coordinator time."""
    uncertainty_ns: int
    """Estimated mapping uncertainty in nanoseconds."""
    anchor_coordinator_ns: int = 0
    """Coordinator midpoint at which ``offset_ns`` was measured."""
    drift_ppm: float = 0.0
    """Additive-offset slope applied around the coordinator anchor."""

    def coordinator_time_ns(self, node_time_ns: int) -> int:
        """Project one node timestamp into coordinator monotonic time."""
        node_projected_ns: int = node_time_ns + self.offset_ns
        drift_adjustment_ns: int = round(
            self.drift_ppm
            * 1e-6
            * (node_projected_ns - self.anchor_coordinator_ns)
        )
        return node_projected_ns + drift_adjustment_ns


@dataclass(slots=True)
class ClockRegistry:
    """Store latest per-node clock mappings behind one lock."""

    _sync_by_node: dict[str, ClockSync] = field(default_factory=dict)
    """Latest immutable mapping keyed by node identifier."""
    _lock: LockType = field(default_factory=Lock)
    """Lock serializing synchronization state access."""
    generation: int = 0
    """Lock-free change counter read by sample-path mapping caches."""

    def set_sync(
        self,
        node_id: str,
        offset_ns: int,
        uncertainty_ns: int,
        *,
        anchor_coordinator_ns: int = 0,
        drift_ppm: float = 0.0,
    ) -> None:
        """Store the latest clock mapping for ``node_id``."""
        mapping: ClockSync = ClockSync(
            offset_ns=offset_ns,
            uncertainty_ns=uncertainty_ns,
            anchor_coordinator_ns=anchor_coordinator_ns,
            drift_ppm=drift_ppm,
        )
        with self._lock:
            self._sync_by_node[node_id] = mapping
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
