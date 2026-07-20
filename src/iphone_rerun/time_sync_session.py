"""Per-Control-connection time synchronization lifecycle."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final
from uuid import uuid4

from iphone_rerun.clock_map import ClockSync
from iphone_rerun.node_registry import NodeConnection
from iphone_rerun.time_sync import TIME_SYNC_WINDOW_SIZE, TimeSyncEngine
from iphone_rerun.v1 import control_pb2


TIME_SYNC_BURST_COUNT: Final[int] = 8
TIME_SYNC_BURST_INTERVAL_SECONDS: Final[float] = 0.1
TIME_SYNC_REFRESH_SECONDS: Final[float] = 30.0
PENDING_TIME_PING_CAP: Final[int] = TIME_SYNC_WINDOW_SIZE


@dataclass(frozen=True, slots=True)
class TimeSyncUpdate:
    """One validated estimate emitted by a connected-node session."""

    node_id: str
    """Stable node receiving the clock update."""
    connection: NodeConnection
    """Control generation that produced the estimate."""
    estimate: ClockSync
    """Canonical node-to-coordinator mapping."""
    coordinator_receive_ns: int
    """Coordinator monotonic receive time for report-age accounting."""


@dataclass(slots=True)
class TimeSyncSession:
    """Own burst/refresh work, pending pings, and one estimator."""

    node_id: str
    """Stable node identifier."""
    connection: NodeConnection
    """Control generation whose queue receives probes."""
    is_current: Callable[[str, NodeConnection], bool]
    """Generation predicate supplied by the node registry."""
    on_update: Callable[[TimeSyncUpdate], None]
    """Publish glue called for each valid estimate."""
    on_error: Callable[[str, str], None]
    """Node-specific protocol error publisher."""
    _engine: TimeSyncEngine = field(default_factory=TimeSyncEngine)
    """Bounded pure-logic time synchronization engine."""
    _pending: dict[str, tuple[int, int]] = field(default_factory=dict)
    """Probe identifiers mapped to refresh id and coordinator send time."""
    _refresh_id: int = 0
    """Latest burst or periodic refresh identifier."""
    _task: asyncio.Task[None] | None = None
    """Initial burst and periodic refresh producer."""

    def start(self) -> None:
        """Start initial burst and periodic refresh work once."""
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Cancel and join refresh work."""
        task: asyncio.Task[None] | None = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def send_ping(self, *, advance_refresh: bool = False) -> str:
        """Queue one timestamped ping and retain immutable send metadata."""
        if advance_refresh:
            self._refresh_id += 1
        ping_id: str = uuid4().hex
        coordinator_send_ns: int = time.monotonic_ns()
        if len(self._pending) >= PENDING_TIME_PING_CAP:
            oldest_ping_id: str = next(iter(self._pending))
            self._pending.pop(oldest_ping_id)
        self._pending[ping_id] = (self._refresh_id, coordinator_send_ns)
        self.connection.queue.put_nowait(
            control_pb2.CoordinatorMessage(
                time_ping=control_pb2.TimePing(
                    ping_id=ping_id,
                    coordinator_send_ns=coordinator_send_ns,
                )
            )
        )
        return ping_id

    def handle_pong(
        self,
        pong: control_pb2.TimePong,
        coordinator_receive_ns: int,
    ) -> None:
        """Validate one pong and emit a typed clock update."""
        pending: tuple[int, int] | None = self._pending.pop(pong.ping_id, None)
        if pending is None:
            return
        refresh_id: int = pending[0]
        coordinator_send_ns: int = pending[1]
        if pong.coordinator_send_ns != coordinator_send_ns:
            self.on_error(
                self.node_id,
                "time-sync pong send timestamp does not match ping",
            )
            return
        try:
            estimate: ClockSync = self._engine.observe(
                coordinator_send_ns,
                pong.node_receive_ns,
                pong.node_send_ns,
                coordinator_receive_ns,
                refresh_id=refresh_id,
            )
        except ValueError as error:
            self.on_error(self.node_id, str(error))
            return
        self.on_update(
            TimeSyncUpdate(
                node_id=self.node_id,
                connection=self.connection,
                estimate=estimate,
                coordinator_receive_ns=coordinator_receive_ns,
            )
        )

    def pending_send(self, ping_id: str) -> tuple[int, int] | None:
        """Return pending metadata for tests and diagnostics."""
        return self._pending.get(ping_id)

    async def _run(self) -> None:
        """Send the initial probe burst and periodic refreshes while current."""
        for probe_index in range(TIME_SYNC_BURST_COUNT):
            if not self.is_current(self.node_id, self.connection):
                return
            self.send_ping()
            if probe_index + 1 < TIME_SYNC_BURST_COUNT:
                await asyncio.sleep(TIME_SYNC_BURST_INTERVAL_SECONDS)
        while self.is_current(self.node_id, self.connection):
            await asyncio.sleep(TIME_SYNC_REFRESH_SECONDS)
            if not self.is_current(self.node_id, self.connection):
                return
            self.send_ping(advance_refresh=True)
