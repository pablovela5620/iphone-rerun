"""Gradio coordinator application with capture and viewer controls."""

import asyncio
import os
import signal
import threading
import time
from _thread import LockType
from collections import OrderedDict, deque
from collections.abc import Generator, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType, MappingProxyType
from typing import Final, Protocol, runtime_checkable

import gradio as gr
import gradio_rerun
import tyro
from iphone_rerun.alignment import AlignmentConfig, AlignmentCoordinator
from iphone_rerun.association import DepthBackfill, FrameAssociator
from iphone_rerun.atomic_json import write_json_atomic
from iphone_rerun.discovery import (
    SERVICE_TYPE,
    CoordinatorAlreadyAdvertisingError,
    ServiceAdvertiser,
)
from iphone_rerun.fanout import ChunkFanout, stream_from
from iphone_rerun.logging_queue import (
    DisposableEventQueue,
    LoggingEnvelope,
    RerunLogEvent,
    SampleLogEvent,
)
from iphone_rerun.node_health import CoordinatorHealth, HealthState
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.samples import (
    ArkitPoseEvent,
    AssociatedFrame,
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.server import DEFAULT_COORDINATOR_PORT, CoordinatorServer
from iphone_rerun.streams import (
    CameraMode,
    POSE_MOTION,
)
from iphone_rerun.status import CoordinatorStatus, NodeStatus

STATUS_FILE: Final[Path] = Path("/tmp/iphone-rerun-status.json")
RRD_TEE_MAX_BYTES: Final[int] = 2_000_000_000
"""Hard size cap for the evidence RRD tee."""
STATUS_SCHEMA_VERSION: Final[int] = 8
LATENCY_WINDOW: Final[int] = 120
LOGGING_QUEUE_CAPACITY: Final[int] = 1024
ASSOCIATED_LOG_CAPACITY: Final[int] = 4096


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Coordinator process and physical alignment-board configuration."""

    host: str = "0.0.0.0"
    port: int = DEFAULT_COORDINATOR_PORT
    auto_start: bool = field(
        default_factory=lambda: os.environ.get("IPHONE_RERUN_AUTO_START", "").lower()
        in {"1", "true"}
    )
    transfer_root: Path = Path("coordinator-recordings")
    board: AlignmentConfig = field(default_factory=AlignmentConfig)


@dataclass(frozen=True, slots=True)
class ModePolicy:
    """Association and depth logging choices for one camera mode."""

    wants_video_association: bool
    """Whether video participates in exact-capture frame association."""
    expects_pose: bool
    """Whether depth and confidence wait for an exact ARKit pose."""
    uses_lidar_depth: bool
    """Whether depth is logged through the calibrated dual-camera LiDAR path."""


MODE_POLICIES: Final[Mapping[CameraMode, ModePolicy]] = MappingProxyType({
    CameraMode.ARKIT: ModePolicy(
        wants_video_association=True,
        expects_pose=True,
        uses_lidar_depth=False,
    ),
    CameraMode.DUAL: ModePolicy(
        wants_video_association=False,
        expects_pose=False,
        uses_lidar_depth=True,
    ),
    CameraMode.ULTRAWIDE: ModePolicy(
        wants_video_association=False,
        expects_pose=False,
        uses_lidar_depth=False,
    ),
})
LEGACY_MODE_POLICY: Final[ModePolicy] = ModePolicy(
    wants_video_association=False,
    expects_pose=False,
    uses_lidar_depth=False,
)
"""Pre-enum behavior for an admitted legacy camera string."""
if set(MODE_POLICIES) != set(CameraMode):
    raise RuntimeError("MODE_POLICIES must define every CameraMode")

NODE_STATE_MARKERS: Final[Mapping[HealthState, str]] = MappingProxyType(
    {
        "ready": "🟢",
        "streaming": "🔵",
        "stalled": "🟠",
        "disconnected": "⚫",
        "connected": "🟡",
        "error": "🔴",
    }
)
"""Color markers used for node lifecycle states in the coordinator UI."""


@runtime_checkable
class LoggingSink(Protocol):
    """Logger calls available to one event dispatch."""

    def on_calibration(self, event: CalibrationEvent) -> None: ...
    def log_video(self, event: VideoSampleEvent, *, camera: CameraMode | str) -> None: ...
    def log_pose(self, event: PoseSampleEvent) -> None: ...
    def log_depth_pinhole(
        self,
        event: DepthSampleEvent,
        pose: ArkitPoseEvent,
    ) -> None: ...
    def log_imu(self, event: ImuSampleEvent) -> None: ...
    def log_lidar_depth(self, event: DepthSampleEvent) -> None: ...
    def log_arkit_depth(
        self,
        event: DepthSampleEvent,
        pose: ArkitPoseEvent | None,
    ) -> None: ...
    def log_confidence(
        self,
        event: ConfidenceSampleEvent,
        *,
        associated_with_depth: bool,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class _NullLogger:
    """Discard logger calls while dispatch still advances association state."""

    def on_calibration(self, _event: CalibrationEvent) -> None:
        """Discard one calibration."""

    def log_video(self, _event: VideoSampleEvent, *, camera: CameraMode) -> None:
        """Discard one video sample."""

    def log_pose(self, _event: PoseSampleEvent) -> None:
        """Discard one pose sample."""

    def log_depth_pinhole(
        self,
        _event: DepthSampleEvent,
        _pose: ArkitPoseEvent,
    ) -> None:
        """Discard one depth-pinhole backfill."""

    def log_imu(self, _event: ImuSampleEvent) -> None:
        """Discard one IMU sample."""

    def log_lidar_depth(self, _event: DepthSampleEvent) -> None:
        """Discard one LiDAR depth sample."""

    def log_arkit_depth(
        self,
        _event: DepthSampleEvent,
        _pose: ArkitPoseEvent | None,
    ) -> None:
        """Discard one ARKit depth sample."""

    def log_confidence(
        self,
        _event: ConfidenceSampleEvent,
        *,
        associated_with_depth: bool,
    ) -> None:
        """Discard one confidence sample."""


_NULL_LOGGER: Final[LoggingSink] = _NullLogger()


def build_status(
    health: CoordinatorHealth,
    auto_start: bool,
    viewer_recording_id: str,
    receive_to_viewer_ms: list[float],
    now_monotonic: float | None = None,
    written_at: float | None = None,
) -> CoordinatorStatus:
    """Build the complete automation status document.

    Args:
        health: Latest aggregate coordinator health snapshot.
        auto_start: Whether handshake-triggered capture is enabled.
        viewer_recording_id: Rerun recording receiving the current capture.
        receive_to_viewer_ms: Recent handoff latency approximations.
        now_monotonic: Override coordinator monotonic time for tests.
        written_at: Override Unix write time for tests.

    Returns:
        Typed schema-version-eight status snapshot.
    """
    now: float = time.monotonic() if now_monotonic is None else now_monotonic
    receive_mean: float = (
        sum(receive_to_viewer_ms) / len(receive_to_viewer_ms)
        if receive_to_viewer_ms
        else 0.0
    )
    receive_max: float = max(receive_to_viewer_ms, default=0.0)
    nodes: dict[str, NodeStatus] = {
        node_id: node_health.to_status(
            now,
            receive_to_viewer_ms_mean=receive_mean,
            receive_to_viewer_ms_max=receive_max,
        )
        for node_id, node_health in health.nodes.items()
    }
    return CoordinatorStatus(
        schema_version=STATUS_SCHEMA_VERSION,
        state=health.state,
        session_id=health.session_id,
        capture=health.capture,
        auto_start=auto_start,
        viewer_recording_id=viewer_recording_id,
        written_at=time.time() if written_at is None else written_at,
        nodes=nodes,
    )


def node_table_markdown(health: CoordinatorHealth) -> str:
    """Render every persistent schema-eight node as a Markdown table.

    Args:
        health: Latest detached coordinator health snapshot.

    Returns:
        Markdown node table with lifecycle, throughput, drops, and clock sync.
    """
    lines: list[str] = [
        "| Node | Model | Camera mode | State | Rate / drops | Sync |",
        "|---|---|---|---|---:|---:|",
    ]
    if not health.nodes:
        lines.append("| — | — | — | Waiting for nodes | — | — |")
        return "\n".join(lines)
    for node_id, node in sorted(health.nodes.items()):
        marker: str = NODE_STATE_MARKERS.get(node.state, "⚪")
        drops: int = node.local_drops + node.observed_drops
        sync_text: str = (
            f"{node.sync.offset_ns / 1_000_000.0:+.2f} ms "
            f"±{node.sync.uncertainty_ns / 1_000_000.0:.2f} ms"
            if node.sync.synchronized
            else "arrival"
        )
        lines.append(
            f"| {node_id} | {node.model or '—'} | {node.camera or '—'} | "
            f"{marker} {node.state} | {node.approx_rate_hz:.1f} Hz / {drops} drops | "
            f"{sync_text} |"
        )
    return "\n".join(lines)


class CoordinatorRuntime:
    """Long-lived gRPC, Rerun, discovery, and fanout runtime."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_COORDINATOR_PORT,
        auto_start: bool = False,
        transfer_root: Path = Path("coordinator-recordings"),
        board: AlignmentConfig | None = None,
    ) -> None:
        """Start the coordinator services and background workers."""
        self.logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun")
        self.alignment: AlignmentCoordinator = AlignmentCoordinator(
            config=AlignmentConfig() if board is None else board,
            artifact_root=transfer_root,
            sink=self.logger,
        )
        self._alignment_capture_id: str = ""
        self._stop_event: threading.Event = threading.Event()
        self._close_condition: threading.Condition = threading.Condition()
        self._closing: bool = False
        self._closed: bool = False
        self._worker_threads: list[threading.Thread] = []
        self._tee_thread: threading.Thread | None = None
        self._latency_lock: LockType = threading.Lock()
        self._oldest_pending_receive_monotonic: float | None = None
        self._receive_to_viewer_ms: deque[float] = deque(maxlen=LATENCY_WINDOW)
        self._logging_queue: DisposableEventQueue = DisposableEventQueue(
            capacity=LOGGING_QUEUE_CAPACITY
        )
        self._logging_boundary: threading.Condition = threading.Condition()
        self._logging_generation: int = 0
        self._logging_in_flight: int = 0
        self._logging_rotating: bool = False
        self._logging_failed_events: int = 0
        self.associator: FrameAssociator = FrameAssociator()
        self._associated_depth_logged: OrderedDict[tuple[str, int, int], None] = OrderedDict()
        self._associated_confidence_logged: OrderedDict[tuple[str, int, int], None] = OrderedDict()
        self._association_epochs: dict[str, int] = {}
        self.server: CoordinatorServer = CoordinatorServer(
            host=host,
            port=port,
            on_sample=self._on_video,
            on_pose=self._on_pose,
            on_imu=self._on_imu,
            on_depth=self._on_depth,
            on_confidence=self._on_confidence,
            on_calibration=self._on_calibration,
            on_capture_start=self._rotate_recording,
            auto_start=auto_start,
            transfer_root=transfer_root,
            clock_registry=self.logger.clock_registry,
        )
        self.loop: asyncio.AbstractEventLoop = asyncio.new_event_loop()
        self.thread: threading.Thread = threading.Thread(
            target=self._run_event_loop,
            name="iphone-rerun-grpc",
            daemon=True,
        )
        self.thread.start()
        start_future: Future[None] = asyncio.run_coroutine_threadsafe(
            self.server.start(), self.loop
        )
        start_future.result(timeout=10.0)
        self.advertiser: ServiceAdvertiser = ServiceAdvertiser(port=self.server.port)
        advertised_address: str = self.advertiser.register()
        print(
            f"advertising {SERVICE_TYPE} on {advertised_address}:{self.server.port}",
            flush=True,
        )
        self.logger.log_status("Waiting for V6 sensor nodes")
        self.fanout: ChunkFanout = ChunkFanout()
        drain_thread: threading.Thread = threading.Thread(
            target=self._drain_forever,
            name="iphone-rerun-drain",
            daemon=True,
        )
        status_thread: threading.Thread = threading.Thread(
            target=self._write_status_forever,
            name="iphone-rerun-status",
            daemon=True,
        )
        logging_thread: threading.Thread = threading.Thread(
            target=self._logging_forever,
            name="iphone-rerun-logging",
            daemon=True,
        )
        self._worker_threads.extend((logging_thread, drain_thread, status_thread))
        logging_thread.start()
        drain_thread.start()
        status_thread.start()
        tee_path: str = os.environ.get("IPHONE_RERUN_RRD_TEE", "")
        if tee_path:
            tee_thread: threading.Thread = threading.Thread(
                target=self._tee_rrd_forever,
                args=(Path(tee_path),),
                name="iphone-rerun-rrd-tee",
                daemon=True,
            )
            self._worker_threads.append(tee_thread)
            self._tee_thread = tee_thread
            tee_thread.start()

    def _run_event_loop(self) -> None:
        """Run the coordinator asyncio loop for the process lifetime."""
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _rotate_recording(self, camera_modes: Sequence[CameraMode | str]) -> bool:
        """Open a fresh viewer recording for the next capture."""
        with self._logging_boundary:
            stuck_generation: int = self._logging_generation
            self._logging_rotating = True
            drained: bool = self._logging_boundary.wait_for(
                lambda: self._logging_in_flight == 0,
                timeout=2.0,
            )
            if not drained:
                print(
                    f"warning: skipping viewer rotation because generation {stuck_generation} is stuck",
                    flush=True,
                )
                self._logging_rotating = False
                self._logging_boundary.notify_all()
                return False
            try:
                try:
                    alignment_drained: bool = self.alignment.wait_idle()
                    if not alignment_drained:
                        self.alignment.retire_generation()
                    self.alignment.persist()
                    recording_id: str = self.logger.rotate_recording(camera_modes)
                except Exception as error:
                    print(f"warning: viewer rotation failed: {error}", flush=True)
                    return False
                if isinstance(self.logger, VideoLogger):
                    for connection in self.server.node_registry.connections():
                        node_id: str = connection.hello.node_id
                        self.logger.register_node(node_id, self.server.camera_for(node_id))
                self._logging_generation += 1
                self._logging_queue.discard_all()
            finally:
                self._logging_rotating = False
                self._logging_boundary.notify_all()
        print(f"viewer recording: {recording_id}", flush=True)
        return True

    def _on_video(self, event: VideoSampleEvent) -> None:
        """Admit accepted video to the disposable live-logging queue."""
        self._admit_logging(event)

    def _on_pose(self, event: PoseSampleEvent) -> None:
        """Admit accepted pose to the disposable live-logging queue."""
        self._admit_logging(event)

    def _on_imu(self, event: ImuSampleEvent) -> None:
        """Admit accepted IMU to the disposable live-logging queue."""
        self._admit_logging(event)

    def _on_depth(self, event: DepthSampleEvent) -> None:
        """Admit accepted depth to the disposable live-logging queue."""
        self._admit_logging(event)

    def _on_confidence(self, event: ConfidenceSampleEvent) -> None:
        """Admit accepted confidence to the disposable live-logging queue."""
        self._admit_logging(event)

    def _on_calibration(self, event: CalibrationEvent) -> None:
        """Admit calibration to the generation-stamped logging queue."""
        with self._logging_boundary:
            self._logging_queue.put(
                LoggingEnvelope.for_calibration(
                    event,
                    self._logging_generation,
                )
            )

    def _admit_logging(self, event: SampleLogEvent) -> None:
        """Queue one event with its immutable server-captured admission context."""
        with self._logging_boundary:
            self._logging_queue.put(
                LoggingEnvelope.for_sample(
                    event,
                    self._logging_generation,
                )
            )

    def _logging_forever(self) -> None:
        """Drain typed events and perform every sample-driven Rerun log off-loop."""
        while not self._stop_event.is_set():
            envelope: LoggingEnvelope | None = self._logging_queue.get(timeout=0.05)
            if envelope is None:
                continue
            try:
                self._log_event(envelope)
            except Exception as error:
                self._logging_failed_events += 1
                message: str = f"logging event dropped: {error}"
                print(message, flush=True)
                self.server.record_logging_error(message)

    def _log_event(self, envelope: LoggingEnvelope) -> None:
        """Map one admitted domain event into Rerun and association state."""
        with self._logging_boundary:
            self._logging_boundary.wait_for(lambda: not self._logging_rotating)
            if envelope.recording_generation != self._logging_generation:
                return
            self._logging_in_flight += 1
        try:
            self._log_current_event(envelope)
        finally:
            with self._logging_boundary:
                self._logging_in_flight -= 1
                if self._logging_in_flight == 0:
                    self._logging_boundary.notify_all()

    def _log_current_event(self, envelope: LoggingEnvelope) -> None:
        """Map one event known to belong to the active viewer recording."""
        current: bool = self._is_current_logging_generation(envelope)
        sink: LoggingSink = self.logger if current else _NULL_LOGGER
        alignment: AlignmentCoordinator | None = self.alignment if current else None
        if alignment is not None:
            self._ensure_alignment_capture(alignment)
        event: RerunLogEvent = envelope.event
        if isinstance(event, CalibrationEvent):
            sink.on_calibration(event)
            if alignment is not None:
                alignment.observe_calibration(event)
            return
        camera: CameraMode | str | None = envelope.camera
        if camera is None:
            raise ValueError("sample logging envelope is missing its camera mode")
        policy: ModePolicy = (
            MODE_POLICIES[camera]
            if isinstance(camera, CameraMode)
            else LEGACY_MODE_POLICY
        )
        self._observe_association_epoch(event.node_id, event.stream_epoch)
        if isinstance(event, VideoSampleEvent):
            sink.log_video(event, camera=camera)
            if alignment is not None:
                alignment.offer_video(event, camera)
            if policy.wants_video_association:
                self.associator.add_video(event)
        elif isinstance(event, PoseSampleEvent):
            sink.log_pose(event)
            if alignment is not None and isinstance(event, ArkitPoseEvent):
                alignment.observe_pose(event)
            backfill: DepthBackfill | None = (
                self.associator.add_pose(event)
                if isinstance(event, ArkitPoseEvent)
                else None
            )
            if backfill is not None:
                sink.log_depth_pinhole(backfill.depth, backfill.pose)
        elif isinstance(event, ImuSampleEvent):
            sink.log_imu(event)
        elif isinstance(event, DepthSampleEvent):
            associated: AssociatedFrame | None = self.associator.add_depth(event)
            depth_key: tuple[str, int, int] = (
                event.node_id,
                event.stream_epoch,
                event.capture_id,
            )
            if not policy.expects_pose or self._remember_associated_log(
                self._associated_depth_logged,
                depth_key,
            ):
                if policy.uses_lidar_depth:
                    sink.log_lidar_depth(event)
                else:
                    sink.log_arkit_depth(
                        event,
                        associated.pose
                        if policy.expects_pose and associated is not None
                        else None,
                    )
            if associated is not None and associated.confidence is not None:
                confidence_key: tuple[str, int, int] = (
                    event.node_id,
                    event.stream_epoch,
                    event.capture_id,
                )
                if self._remember_associated_log(
                    self._associated_confidence_logged,
                    confidence_key,
                ):
                    sink.log_confidence(
                        associated.confidence,
                        associated_with_depth=policy.expects_pose,
                    )
        else:
            associated: AssociatedFrame | None = self.associator.add_confidence(event)
            confidence_key: tuple[str, int, int] = (
                event.node_id,
                event.stream_epoch,
                event.capture_id,
            )
            if associated is not None and self._remember_associated_log(
                self._associated_confidence_logged, confidence_key
            ):
                sink.log_confidence(
                    event,
                    associated_with_depth=policy.expects_pose,
                )
        self._track_receive(event.receive_monotonic)

    def _ensure_alignment_capture(self, alignment: AlignmentCoordinator) -> None:
        """Adopt auto-start capture IDs before the first sampled frame arrives."""
        capture_id: str = self.server.health.capture.capture_id
        if capture_id and capture_id != self._alignment_capture_id:
            alignment.start_capture(capture_id)
            self._alignment_capture_id = capture_id

    def _is_current_logging_generation(self, envelope: LoggingEnvelope) -> bool:
        """Return whether another capture boundary has not superseded an envelope."""
        with self._logging_boundary:
            return envelope.recording_generation == self._logging_generation

    def _observe_association_epoch(self, node_id: str, stream_epoch: int) -> None:
        """Clear per-capture logging tombstones when a node changes epoch."""
        previous_epoch: int | None = self._association_epochs.get(node_id)
        if previous_epoch is not None and previous_epoch != stream_epoch:
            self._associated_depth_logged.clear()
            self._associated_confidence_logged.clear()
        self._association_epochs[node_id] = stream_epoch

    @staticmethod
    def _remember_associated_log(
        logged: OrderedDict[tuple[str, int, int], None],
        key: tuple[str, int, int],
    ) -> bool:
        """Remember one associated image log in bounded newest-first state."""
        if key in logged:
            return False
        logged[key] = None
        if len(logged) > ASSOCIATED_LOG_CAPACITY:
            logged.popitem(last=False)
        return True

    def _track_receive(self, receive_monotonic: float) -> None:
        """Retain the oldest independently logged sample since the last drain."""
        with self._latency_lock:
            if self._oldest_pending_receive_monotonic is None:
                self._oldest_pending_receive_monotonic = receive_monotonic

    def _drain_forever(self) -> None:
        """Drain RRD bytes and publish them to all attached viewers.

        Receive-to-viewer latency is approximated at each nonempty drain as
        the time from the oldest accepted sample since the preceding drain to
        the moment that drain's bytes are handed to viewer queues.
        """
        while not self._stop_event.is_set():
            chunk: bytes = self.logger.drain()
            if not chunk:
                self._stop_event.wait(0.05)
                continue
            now: float = time.monotonic()
            with self._latency_lock:
                if self._oldest_pending_receive_monotonic is not None:
                    oldest: float = self._oldest_pending_receive_monotonic
                    self._oldest_pending_receive_monotonic = None
                    self._receive_to_viewer_ms.append(max(0.0, now - oldest) * 1000.0)
            self.fanout.publish(chunk)

    def stream_chunks(self) -> Generator[bytes, None, None]:
        """Yield serialized RRD chunks for one viewer session."""
        yield from stream_from(
            self.fanout,
            on_subscribed=self.logger.replay_static_state,
        )

    def _tee_rrd_forever(self, path: Path) -> None:
        """Append the live viewer chunk stream to an evidence RRD file.

        Stops at ``RRD_TEE_MAX_BYTES`` — an evidence file, not an archive; an
        unbounded tee once filled the coordinator's disk mid-capture.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        written: int = path.stat().st_size if path.exists() else 0
        if written >= RRD_TEE_MAX_BYTES:
            print(
                f"rrd tee: stopped at {written / 1e9:.1f} GB cap ({path})",
                flush=True,
            )
            return
        with path.open("ab") as sink:
            for chunk in stream_from(
                self.fanout,
                on_subscribed=self.logger.replay_static_state,
                stop_event=self._stop_event,
            ):
                remaining: int = RRD_TEE_MAX_BYTES - written
                accepted: bytes = chunk[:remaining]
                sink.write(accepted)
                written += len(accepted)
                if written >= RRD_TEE_MAX_BYTES:
                    print(
                        f"rrd tee: stopped at {written / 1e9:.1f} GB cap ({path})",
                        flush=True,
                    )
                    return

    def start_capture(self) -> str:
        """Thread-safely request device capture START."""
        future: Future[str] = asyncio.run_coroutine_threadsafe(
            self.server.start_capture(), self.loop
        )
        capture_id: str = future.result(timeout=10.0)
        if self._alignment_capture_id != capture_id:
            self.alignment.start_capture(capture_id)
            self._alignment_capture_id = capture_id
        return capture_id

    def stop_capture(self) -> str:
        """Thread-safely request device capture STOP."""
        future: Future[str] = asyncio.run_coroutine_threadsafe(
            self.server.stop_capture(), self.loop
        )
        command_id: str = future.result(timeout=10.0)
        self.alignment.wait_idle()
        self.alignment.persist()
        return command_id

    def free_node_storage(self) -> str:
        """Thread-safely request local recording deletion from every node."""
        future: Future[str] = asyncio.run_coroutine_threadsafe(
            self.server.request_delete_recordings(), self.loop
        )
        command_id: str = future.result(timeout=10.0)
        print(f"requested node recording deletion: command_id={command_id}", flush=True)
        return command_id

    def status_markdown(self, health: CoordinatorHealth | None = None) -> str:
        """Render the session-scoped coordinator summary as Markdown."""
        snapshot: CoordinatorHealth = self.server.health if health is None else health
        return (
            f"**State:** {snapshot.state} · **Session:** {snapshot.session_id} · "
            f"**Capture:** {snapshot.capture.capture_id or '—'} · "
            f"**Auto-start:** {'on' if self.server.auto_start else 'off'}"
        )

    def current_status(self) -> CoordinatorStatus:
        """Return the latest schema-version-eight status snapshot."""
        with self._latency_lock:
            receive_latencies: list[float] = list(self._receive_to_viewer_ms)
        return build_status(
            health=self.server.health,
            auto_start=self.server.auto_start,
            viewer_recording_id=self.logger.recording_id,
            receive_to_viewer_ms=receive_latencies,
        )

    def _write_status_forever(self) -> None:
        """Rewrite the machine-readable status file once per second."""
        while not self._stop_event.is_set():
            self.server.record_association_stats(self.associator.snapshot())
            self.server.record_logging_drops(
                self._logging_queue.dropped_events + self._logging_failed_events
            )
            write_json_atomic(STATUS_FILE, self.current_status())
            self._stop_event.wait(1.0)

    def close(self) -> None:
        """Release discovery, gRPC, event-loop, and worker resources."""
        condition: threading.Condition = self._close_condition
        with condition:
            if self._closed:
                return
            if self._closing:
                condition.wait_for(lambda: self._closed)
                return
            self._closing = True
        self._stop_event.set()
        try:
            try:
                self.advertiser.unregister()
            finally:
                try:
                    stop_future: Future[None] = asyncio.run_coroutine_threadsafe(
                        self.server.stop(),
                        self.loop,
                    )
                    stop_future.result(timeout=10.0)
                finally:
                    self.loop.call_soon_threadsafe(self.loop.stop)
                    self.thread.join(timeout=10.0)
                    for worker_thread in self._worker_threads:
                        worker_thread.join(timeout=2.0)
                    tee_thread: threading.Thread | None = getattr(self, "_tee_thread", None)
                    if tee_thread is not None:
                        tee_thread.join()
                    self.alignment.close()
        finally:
            with condition:
                self._closed = True
                self._closing = False
                condition.notify_all()


def _set_capturing(active: bool) -> "tuple[gr.Button, gr.Button]":
    """Return capture-button interactivity for the given capture state.

    Args:
        active: Whether capture (and its live view) is running.

    Returns:
        Updated (capture_start, capture_stop) button states.
    """
    return gr.Button(interactive=not active), gr.Button(interactive=active)


def build_app(runtime: CoordinatorRuntime) -> gr.Blocks:
    """Build one capture control whose live view starts and stops with it."""
    blocks: gr.Blocks
    with gr.Blocks(title="iPhone Rerun") as blocks:
        gr.Markdown("# iPhone Rerun")
        status: gr.Markdown = gr.Markdown(runtime.status_markdown())
        gr.Markdown("## Nodes")
        node_table: gr.Markdown = gr.Markdown(node_table_markdown(runtime.server.health))
        gr.Markdown("## Device capture")
        with gr.Row():
            capture_start: gr.Button = gr.Button("Start capture", variant="primary")
            capture_stop: gr.Button = gr.Button("Stop capture", interactive=False)
            free_storage: gr.Button = gr.Button("Free node storage")
        viewer: gradio_rerun.Rerun = gradio_rerun.Rerun(streaming=True, height=640)
        timer: gr.Timer = gr.Timer(1.0)
        start_event = capture_start.click(
            fn=runtime.start_capture,
            show_progress="hidden",
        ).then(
            fn=lambda: _set_capturing(True),
            outputs=[capture_start, capture_stop],
            show_progress="hidden",
        ).then(
            fn=runtime.stream_chunks,
            outputs=viewer,
            show_progress="hidden",
            concurrency_limit=None,
        )
        capture_stop.click(
            fn=runtime.stop_capture,
            show_progress="hidden",
            cancels=[start_event],
        ).then(
            fn=lambda: _set_capturing(False),
            outputs=[capture_start, capture_stop],
            show_progress="hidden",
        )
        free_storage.click(
            fn=runtime.free_node_storage,
            show_progress="hidden",
        )

        def refresh() -> "tuple[str, str, gr.Button, gr.Button]":
            """Refresh coordinator, nodes, and truthful auto-start button states."""
            health: CoordinatorHealth = runtime.server.health
            return (
                runtime.status_markdown(health),
                node_table_markdown(health),
                *_set_capturing(health.capture.active),
            )

        timer.tick(
            fn=refresh,
            outputs=[status, node_table, capture_start, capture_stop],
            show_progress="hidden",
        )
    return blocks


class _ShutdownSignalState:
    """SIGTERM state shared between startup and the installed handler."""

    def __init__(self) -> None:
        self.requested: bool = False
        self.runtime_ready: bool = False


def _install_sigterm_handler() -> _ShutdownSignalState:
    """Request shutdown without running cleanup inside the signal callback."""
    state = _ShutdownSignalState()

    def handle_sigterm(_signum: int, _frame: FrameType | None) -> None:
        state.requested = True
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if state.runtime_ready:
            raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_sigterm)
    return state


def main(config: AppConfig | None = None) -> None:
    """Start the web UI, optionally auto-starting via IPHONE_RERUN_AUTO_START.

    ``IPHONE_RERUN_AUTO_START`` enables handshake-triggered capture only for
    the case-insensitive truthy values ``1`` and ``true``; it defaults off.
    """
    runtime: CoordinatorRuntime | None = None
    shutdown: _ShutdownSignalState = _install_sigterm_handler()
    resolved_config: AppConfig = AppConfig() if config is None else config
    try:
        try:
            runtime = CoordinatorRuntime(
                host=resolved_config.host,
                port=resolved_config.port,
                auto_start=resolved_config.auto_start,
                transfer_root=resolved_config.transfer_root,
                board=resolved_config.board,
            )
        except RuntimeError as error:
            print(str(error), flush=True)
            raise SystemExit(1) from None
        shutdown.runtime_ready = True
        if shutdown.requested:
            raise SystemExit(0)
        app: gr.Blocks = build_app(runtime)
        server_port: int = int(os.environ.get("IPHONE_RERUN_UI_PORT", "7860"))
        app.launch(server_name="0.0.0.0", server_port=server_port, show_error=True)
    except KeyboardInterrupt:
        pass
    finally:
        if runtime is not None:
            runtime.close()


if __name__ == "__main__":
    main(tyro.cli(AppConfig))
