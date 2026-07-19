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


@dataclass(slots=True)
class ClockRegistry:
    """Store latest per-node clock mappings behind one lock."""

    _sync_by_node: dict[str, ClockSync] = field(default_factory=dict)
    """Latest immutable mapping keyed by node identifier."""
    _lock: LockType = field(default_factory=Lock)
    """Lock serializing synchronization state access."""

    def set_sync(self, node_id: str, offset_ns: int, uncertainty_ns: int) -> None:
        """Store the latest clock mapping for ``node_id``."""
        mapping: ClockSync = ClockSync(offset_ns=offset_ns, uncertainty_ns=uncertainty_ns)
        with self._lock:
            self._sync_by_node[node_id] = mapping

    def sync(self, node_id: str) -> ClockSync | None:
        """Return the latest immutable mapping for ``node_id``, if known."""
        with self._lock:
            return self._sync_by_node.get(node_id)

    def clear_node(self, node_id: str) -> None:
        """Remove one node mapping before a fresh Control synchronization."""
        with self._lock:
            self._sync_by_node.pop(node_id, None)

    def clear(self) -> None:
        """Remove all stored node mappings."""
        with self._lock:
            self._sync_by_node.clear()
