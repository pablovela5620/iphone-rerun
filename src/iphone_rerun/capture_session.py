"""Capture lifecycle state machine and welcome reconciliation decisions."""

import asyncio
import time
from _thread import LockType
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Final, TypeAlias
from uuid import uuid4

from iphone_rerun.clock_map import ClockSync
from iphone_rerun.health_store import HealthStore
from iphone_rerun.node_registry import NodeConnection, NodeRegistry, NodeStats
from iphone_rerun.status import CaptureStatus
from iphone_rerun.streams import CameraMode
from iphone_rerun.sync_report_writer import CaptureReportSnapshot, SyncReportWriter
from iphone_rerun.v1 import control_pb2


SYNC_HISTORY_CAPACITY: Final[int] = 512


@dataclass(frozen=True, slots=True)
class CaptureSyncStats:
    """Report-only synchronization state retained across reconnects."""

    samples: int = 0
    """Probe samples retained by the latest estimator publication."""
    last_estimate_coordinator_ns: int | None = None
    """Coordinator monotonic receive time of the latest publication."""
    history: deque[ClockSync] = field(
        default_factory=lambda: deque(maxlen=SYNC_HISTORY_CAPACITY)
    )
    """Affine mappings published while the current capture is active."""


@dataclass(frozen=True, slots=True)
class Idle:
    """Inactive desired capture state."""

    stop_command_id: str
    """Idempotent STOP replayed while the session remains inactive."""
    session_stopped_recordings: frozenset[tuple[str, str]]
    """Node/recording pairs explicitly stopped by this coordinator session."""
    capture_id: str = ""
    """Most recent capture identifier retained in status while inactive."""


@dataclass(frozen=True, slots=True)
class Preparing:
    """One coalesced capture preparation in flight."""

    task: asyncio.Task[str]
    """Single task shared by every concurrent START caller."""
    membership: tuple[NodeConnection, ...]
    """Connection generation set currently being prepared."""
    idle: Idle
    """Inactive state restored if preparation fails."""


@dataclass(frozen=True, slots=True)
class CaptureRun:
    """Active capture membership and immutable-report inputs."""

    capture: CaptureStatus
    """Coordinator-owned active capture boundary."""
    node_ids: frozenset[str]
    """Every node adopted into this capture."""
    recording_ids: frozenset[str]
    """Known node recording identifiers for accepted artifacts."""
    sync_by_node: dict[str, CaptureSyncStats]
    """Capture-scoped clock history keyed by participant."""


@dataclass(frozen=True, slots=True)
class Active:
    """Committed capture state."""

    run: CaptureRun
    """Active capture boundary, membership, and report inputs."""
    idle: Idle
    """Prior inactive history retained for the next STOP state."""


CaptureState: TypeAlias = Idle | Preparing | Active


@dataclass(frozen=True, slots=True)
class ReplayStart:
    """Replay the committed capture START to a joining node."""

    command_id: str


@dataclass(frozen=True, slots=True)
class ReplayStop:
    """Replay the session's idempotent STOP to a returning recording."""

    command_id: str


@dataclass(frozen=True, slots=True)
class StartNewCapture:
    """Join or create the session's coalesced capture preparation."""


@dataclass(frozen=True, slots=True)
class Noop:
    """Leave the node in its reported inactive state."""


WelcomeAction: TypeAlias = ReplayStart | ReplayStop | StartNewCapture | Noop


def reconcile_on_welcome(
    hello: control_pb2.NodeHello,
    capture_state: CaptureState,
    session_stopped: bool,
    *,
    auto_start: bool,
) -> WelcomeAction:
    """Return the single welcome action for capture and recording state."""
    if isinstance(capture_state, Active):
        return ReplayStart(capture_state.run.capture.capture_id)
    idle: Idle = capture_state.idle if isinstance(capture_state, Preparing) else capture_state
    if hello.recording.active and session_stopped:
        return ReplayStop(idle.stop_command_id)
    if hello.recording.active or auto_start:
        return StartNewCapture()
    return Noop()


class CaptureController:
    """Own all capture lifecycle state behind the shared health lock."""

    def __init__(
        self,
        *,
        session_id: str,
        lock: LockType,
        registry: NodeRegistry,
        health: HealthStore,
        on_prepare: Callable[[Sequence[CameraMode | str]], bool],
        writer: SyncReportWriter,
    ) -> None:
        """Create an inactive capture controller."""
        self.session_id: str = session_id
        self.lock: LockType = lock
        self.registry: NodeRegistry = registry
        self.health: HealthStore = health
        self.on_prepare: Callable[[Sequence[CameraMode | str]], bool] = on_prepare
        self.writer: SyncReportWriter = writer
        self._state: CaptureState = Idle("", frozenset())

    @property
    def state(self) -> CaptureState:
        """Return the current immutable state object."""
        with self.lock:
            return self._state

    @property
    def status(self) -> CaptureStatus:
        """Return the coordinator-owned capture boundary."""
        with self.lock:
            return self.status_locked()

    def status_locked(self) -> CaptureStatus:
        """Return the capture boundary while the shared lock is held."""
        state: CaptureState = self._state
        if isinstance(state, Active):
            return state.run.capture
        idle: Idle = state.idle if isinstance(state, Preparing) else state
        return CaptureStatus(active=False, started_at=None, capture_id=idle.capture_id)

    async def start(self) -> str:
        """Coalesce preparation and broadcast one START to current nodes."""
        with self.lock:
            state: CaptureState = self._state
            if isinstance(state, Active):
                capture_id: str = state.run.capture.capture_id
                connections: list[NodeConnection] = self.registry.connections()
                task: asyncio.Task[str] | None = None
            elif isinstance(state, Preparing):
                task = state.task
                connections = []
                capture_id = ""
            else:
                task = asyncio.create_task(self._start_once(state))
                self._state = Preparing(task=task, membership=(), idle=state)
                connections = []
                capture_id = ""
        if task is not None:
            return await asyncio.shield(task)
        for connection in connections:
            connection.enqueue_command(
                control_pb2.COMMAND_TYPE_START,
                command_id=capture_id,
            )
        return capture_id

    async def _start_once(self, idle: Idle) -> str:
        """Prepare and commit one capture for all coalesced START callers."""
        task: asyncio.Task[str] = asyncio.current_task()  # type: ignore[assignment]
        try:
            while True:
                connections: list[NodeConnection] = self.registry.connections()
                if not connections:
                    raise RuntimeError("no node is connected")
                with self.lock:
                    self._state = Preparing(task=task, membership=tuple(connections), idle=idle)
                cameras: list[CameraMode | str] = [
                    camera
                    for connection in connections
                    if (camera := self.health.camera_for(connection.hello.node_id)) != ""
                ]
                prepared: bool = await asyncio.get_running_loop().run_in_executor(
                    None,
                    self.on_prepare,
                    cameras,
                )
                if not prepared:
                    raise RuntimeError("capture preparation failed; retry START")
                if any(
                    not self.registry.is_current(connection.hello.node_id, connection)
                    for connection in connections
                ):
                    raise RuntimeError("connection changed while preparing START; retry")
                if self.registry.node_ids() != {
                    connection.hello.node_id for connection in connections
                }:
                    continue
                break
            capture_id: str = uuid4().hex
            with self.lock:
                state: CaptureState = self._state
                if not isinstance(state, Preparing) or state.task is not task:
                    if isinstance(state, Active):
                        return state.run.capture.capture_id
                    raise RuntimeError("capture preparation was superseded")
                node_ids: frozenset[str] = frozenset(
                    connection.hello.node_id for connection in connections
                )
                health_by_node = self.health.report_health_locked()
                recording_ids: frozenset[str] = frozenset(
                    health.recording.recording_id
                    for health in health_by_node.values()
                    if health.recording.active and health.recording.recording_id
                )
                sync_by_node: dict[str, CaptureSyncStats] = {}
                for node_id in node_ids:
                    stats: NodeStats | None = self.registry.stats(node_id)
                    sync_by_node[node_id] = CaptureSyncStats(
                        samples=0 if stats is None else stats.sync_samples,
                        last_estimate_coordinator_ns=(
                            None if stats is None else stats.last_sync_coordinator_ns
                        ),
                    )
                run: CaptureRun = CaptureRun(
                    capture=CaptureStatus(
                        active=True,
                        started_at=time.time(),
                        capture_id=capture_id,
                    ),
                    node_ids=node_ids,
                    recording_ids=recording_ids,
                    sync_by_node=sync_by_node,
                )
                self._state = Active(run=run, idle=idle)
            for connection in connections:
                connection.enqueue_command(
                    control_pb2.COMMAND_TYPE_START,
                    command_id=capture_id,
                )
            return capture_id
        except BaseException:
            with self.lock:
                state = self._state
                if isinstance(state, Preparing) and state.task is task:
                    self._state = idle
            raise

    async def stop(self) -> str:
        """Commit inactive state, broadcast STOP, and write an immutable report."""
        command_id: str = uuid4().hex
        with self.lock:
            state: CaptureState = self._state
            if not isinstance(state, Active):
                raise RuntimeError("capture is not active")
            stopped_run: CaptureRun = state.run
            stopped_recordings: set[tuple[str, str]] = set(
                state.idle.session_stopped_recordings
            )
            health_by_node = self.health.report_health_locked()
            for node_id in self.registry.node_ids():
                health = health_by_node.get(node_id)
                if health is not None and health.recording.active and health.recording.recording_id:
                    stopped_recordings.add((node_id, health.recording.recording_id))
            self._state = Idle(
                stop_command_id=command_id,
                session_stopped_recordings=frozenset(stopped_recordings),
                capture_id=stopped_run.capture.capture_id,
            )
            snapshot: CaptureReportSnapshot = self._report_inputs_locked(stopped_run)
        for connection in self.registry.connections():
            connection.enqueue_command(
                control_pb2.COMMAND_TYPE_STOP,
                command_id=command_id,
            )
        await asyncio.get_running_loop().run_in_executor(None, self.writer.write, snapshot)
        return command_id

    async def write_active_report(self) -> None:
        """Write the active capture report during coordinator shutdown."""
        snapshot: CaptureReportSnapshot | None = self.report_inputs()
        if snapshot is not None:
            await asyncio.get_running_loop().run_in_executor(None, self.writer.write, snapshot)

    def adopt_node_locked(self, node_id: str, recording_id: str) -> None:
        """Adopt a newly registered node while the shared lock is held."""
        state: CaptureState = self._state
        if not isinstance(state, Active):
            return
        run: CaptureRun = state.run
        recording_ids: frozenset[str] = (
            run.recording_ids | {recording_id} if recording_id else run.recording_ids
        )
        sync_by_node: dict[str, CaptureSyncStats] = dict(run.sync_by_node)
        sync_by_node[node_id] = CaptureSyncStats()
        self._state = Active(
            run=replace(
                run,
                node_ids=run.node_ids | {node_id},
                recording_ids=recording_ids,
                sync_by_node=sync_by_node,
            ),
            idle=state.idle,
        )

    def note_recording_locked(self, recording_id: str) -> None:
        """Add one active recording while the shared lock is held."""
        state: CaptureState = self._state
        if isinstance(state, Active) and recording_id:
            self._state = Active(
                run=replace(state.run, recording_ids=state.run.recording_ids | {recording_id}),
                idle=state.idle,
            )

    def note_estimate_locked(
        self,
        node_id: str,
        estimate: ClockSync,
        coordinator_receive_ns: int,
    ) -> None:
        """Append one published mapping while the shared lock is held."""
        state: CaptureState = self._state
        if not isinstance(state, Active) or node_id not in state.run.node_ids:
            return
        sync_by_node: dict[str, CaptureSyncStats] = dict(state.run.sync_by_node)
        capture_stats: CaptureSyncStats = sync_by_node.setdefault(node_id, CaptureSyncStats())
        capture_stats.history.append(estimate)
        sync_by_node[node_id] = replace(
            capture_stats,
            samples=estimate.samples,
            last_estimate_coordinator_ns=coordinator_receive_ns,
        )
        self._state = Active(
            run=replace(state.run, sync_by_node=sync_by_node),
            idle=state.idle,
        )

    def session_stopped(self, node_id: str, recording_id: str) -> bool:
        """Return whether this session explicitly stopped one node recording."""
        with self.lock:
            state: CaptureState = self._state
            idle: Idle = (
                state.idle if isinstance(state, (Preparing, Active)) else state
            )
            return (node_id, recording_id) in idle.session_stopped_recordings

    def report_inputs(self) -> CaptureReportSnapshot | None:
        """Return an immutable active-capture report snapshot, if active."""
        with self.lock:
            state: CaptureState = self._state
            if not isinstance(state, Active):
                return None
            return self._report_inputs_locked(state.run)

    def _report_inputs_locked(self, run: CaptureRun) -> CaptureReportSnapshot:
        """Build one immutable report snapshot while the shared lock is held."""
        now_ns: int = time.monotonic_ns()
        health_by_node = self.health.report_health_locked()
        sync_by_node: dict[str, ClockSync] = {
            node_id: replace(
                health.sync,
                samples=run.sync_by_node.get(node_id, CaptureSyncStats()).samples,
            )
            for node_id, health in health_by_node.items()
            if node_id in run.node_ids
        }
        recording_ids: set[str] = set(run.recording_ids)
        recording_ids.update(
            health.recording.recording_id
            for health in health_by_node.values()
            if health.recording.active and health.recording.recording_id
        )
        return CaptureReportSnapshot(
            capture=run.capture,
            session_id=self.session_id,
            written_at=time.time(),
            sync_by_node=sync_by_node,
            estimate_age_seconds_by_node={
                node_id: max(0, now_ns - stats.last_estimate_coordinator_ns)
                / 1_000_000_000.0
                for node_id, stats in run.sync_by_node.items()
                if stats.last_estimate_coordinator_ns is not None
            },
            history_by_node={
                node_id: tuple(stats.history)
                for node_id, stats in run.sync_by_node.items()
            },
            recording_ids=frozenset(recording_ids),
        )
