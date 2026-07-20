"""Connected-node ownership, rolling statistics, and symmetric teardown."""

import asyncio
from _thread import LockType
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final, Protocol, runtime_checkable
from uuid import uuid4

from iphone_rerun.v1 import control_pb2


ROLLING_SAMPLE_COUNT: Final[int] = 120


@runtime_checkable
class TimeSyncSessionHandle(Protocol):
    """Lifecycle surface owned by a connected node's time-sync session."""

    def start(self) -> None:
        """Start initial burst and periodic refresh work."""

    async def stop(self) -> None:
        """Cancel and join refresh work."""

    def send_ping(self, *, advance_refresh: bool = False) -> str:
        """Queue one timestamped probe."""

    def handle_pong(
        self,
        pong: control_pb2.TimePong,
        coordinator_receive_ns: int,
    ) -> None:
        """Consume one pong response."""


@dataclass(slots=True)
class NodeConnection:
    """Live Control ownership and reliable outbound state for one node."""

    token: str
    """Opaque identity of this Control stream generation."""
    queue: asyncio.Queue[control_pb2.CoordinatorMessage]
    """Reliable messages awaiting delivery to this node."""
    pending_commands: set[str] = field(default_factory=set)
    """Command identifiers whose acknowledgements remain outstanding."""
    pending_configurations: set[str] = field(default_factory=set)
    """Configuration identifiers awaiting matching acknowledgements."""
    peer: str = ""
    """gRPC transport peer shared by this node's data streams."""
    hello: control_pb2.NodeHello = field(default_factory=control_pb2.NodeHello)
    """Latest validated handshake metadata for this node."""
    generation: int = 0
    """Process-monotonic Control generation used by data fencing."""
    time_sync: TimeSyncSessionHandle | None = None
    """Per-connection time synchronization lifecycle owner."""

    def enqueue_command(
        self,
        command_type: int,
        *,
        command_id: str | None = None,
    ) -> str:
        """Put one command on this Control connection's reliable queue."""
        resolved_command_id: str = command_id or uuid4().hex
        command: control_pb2.Command = control_pb2.Command(
            command_id=resolved_command_id,
            type=command_type,
        )
        self.pending_commands.add(resolved_command_id)
        self.queue.put_nowait(control_pb2.CoordinatorMessage(command=command))
        return resolved_command_id


@dataclass(frozen=True, slots=True)
class NodeStats:
    """Connection-generation rolling state for one registered node."""

    sample_times: deque[float] = field(
        default_factory=lambda: deque(maxlen=ROLLING_SAMPLE_COUNT)
    )
    """Recent accepted video receive times used for aggregate rate."""
    stream_sample_times: dict[str, deque[float]] = field(default_factory=dict)
    """Recent accepted receive times keyed by logical stream identifier."""
    capture_to_send_ms: deque[float] = field(
        default_factory=lambda: deque(maxlen=ROLLING_SAMPLE_COUNT)
    )
    """Recent video capture-to-send latencies in milliseconds."""
    sync_samples: int = 0
    """Probe samples retained by the connection's time-sync session."""
    last_sync_coordinator_ns: int | None = None
    """Coordinator receive time of the latest published clock estimate."""
    streaming_since_monotonic: float | None = None
    """Receive-clock time at which streaming began without a sample."""


@dataclass(slots=True)
class NodeRegistry:
    """Own current Control generations and their rolling statistics."""

    lock: LockType
    """Shared lock guarding statistics and health/calibration callbacks."""
    on_register: Callable[[NodeConnection], None]
    """Locked callback creating health/calibration handles for a generation."""
    on_disconnect: Callable[[NodeConnection], str]
    """Callback atomically persisting a disconnected-node snapshot."""
    _connections: dict[str, NodeConnection] = field(default_factory=dict)
    """Current live Control connection keyed by node identifier."""
    _stats_by_node: dict[str, NodeStats] = field(default_factory=dict)
    """Rolling current-generation statistics keyed by node identifier."""
    _generation: int = 0
    """Process-monotonic Control generation."""

    def new_connection(
        self,
        hello: control_pb2.NodeHello,
        *,
        peer: str,
    ) -> NodeConnection:
        """Construct and register the next Control generation for ``hello``."""
        self._generation += 1
        connection: NodeConnection = NodeConnection(
            token=uuid4().hex,
            queue=asyncio.Queue(),
            peer=peer,
            hello=hello,
            generation=self._generation,
        )
        self.register(connection)
        return connection

    def register(self, connection: NodeConnection) -> str:
        """Register one Control generation and reset its rolling state."""
        node_id: str = connection.hello.node_id
        self._connections[node_id] = connection
        with self.lock:
            self._stats_by_node[node_id] = NodeStats()
            self.on_register(connection)
        return node_id

    def get(self, node_id: str) -> NodeConnection | None:
        """Return the current connection for ``node_id``."""
        return self._connections.get(node_id)

    def is_current(self, node_id: str, connection: NodeConnection) -> bool:
        """Return whether ``connection`` still owns ``node_id``."""
        return self._connections.get(node_id) is connection

    def connections(self) -> list[NodeConnection]:
        """Return a detached list of current connections."""
        return list(self._connections.values())

    def node_ids(self) -> set[str]:
        """Return current connected node identifiers."""
        return set(self._connections)

    def by_peer(self, peer: str) -> dict[str, NodeConnection]:
        """Return current connections sharing one transport peer."""
        return {
            node_id: connection
            for node_id, connection in self._connections.items()
            if connection.peer == peer
        }

    def stats(self, node_id: str) -> NodeStats | None:
        """Return current rolling statistics for ``node_id``."""
        return self._stats_by_node.get(node_id)

    def replace_stats(self, node_id: str, stats: NodeStats) -> None:
        """Replace statistics only while ``node_id`` remains registered."""
        if node_id in self._stats_by_node:
            self._stats_by_node[node_id] = stats

    def supersede(self, node_id: str, connection: NodeConnection) -> str | None:
        """Atomically tear down ``connection`` only if it is still current."""
        if not self.is_current(node_id, connection):
            return None
        self._connections.pop(node_id, None)
        with self.lock:
            self._stats_by_node.pop(node_id, None)
            recording_id: str = self.on_disconnect(connection)
        return recording_id

    def mark_all_disconnected(self) -> None:
        """Publish disconnect snapshots for every current connection."""
        with self.lock:
            for connection in self.connections():
                self.on_disconnect(connection)
