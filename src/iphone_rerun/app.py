"""Gradio coordinator application with capture and viewer controls."""

import asyncio
import os
import signal
import threading
import time
from _thread import LockType
from collections import OrderedDict, deque
from collections.abc import Generator
from concurrent.futures import Future
from pathlib import Path
from types import FrameType
from typing import Final

import gradio as gr
import gradio_rerun
from serde.json import to_json

from iphone_rerun.association import DepthBackfill, FrameAssociator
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
)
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
from iphone_rerun.server import DEFAULT_COORDINATOR_PORT, CoordinatorServer, NodeHealth
from iphone_rerun.streams import (
    ARKIT_CAMERA,
    CameraMode,
    CONFIDENCE_ARKIT,
    DEPTH_ARKIT,
    DEPTH_LIDAR,
    IMU_MOTION,
    POSE_ARKIT,
    POSE_MOTION,
)
from iphone_rerun.status import (
    AppliedStreamStatus,
    CalibrationStatus,
    CapabilityStatus,
    CoordinatorStatus,
    RecordingStatus,
    StreamStatus,
)

STATUS_FILE: Final[Path] = Path("/tmp/iphone-rerun-status.json")
STATUS_SCHEMA_VERSION: Final[int] = 7
LATENCY_WINDOW: Final[int] = 120
LOGGING_QUEUE_CAPACITY: Final[int] = 1024
ASSOCIATED_LOG_CAPACITY: Final[int] = 4096


def build_configuration_request(
    imu_enabled: bool,
    depth_enabled: bool,
    confidence_enabled: bool,
) -> dict[str, bool]:
    """Build the configurable subset of node-advertised stream identifiers."""
    return {
        POSE_ARKIT: True,
        IMU_MOTION: imu_enabled,
        DEPTH_ARKIT: depth_enabled,
        DEPTH_LIDAR: depth_enabled,
        CONFIDENCE_ARKIT: confidence_enabled,
    }


def build_status(
    health: NodeHealth,
    auto_start: bool,
    viewer_recording_id: str,
    receive_to_viewer_ms: list[float],
    now_monotonic: float | None = None,
    written_at: float | None = None,
) -> CoordinatorStatus:
    """Build the complete automation status document.

    Args:
        health: Latest derived node health snapshot.
        auto_start: Whether handshake-triggered capture is enabled.
        viewer_recording_id: Rerun recording receiving the current capture.
        receive_to_viewer_ms: Recent handoff latency approximations.
        now_monotonic: Override coordinator monotonic time for tests.
        written_at: Override Unix write time for tests.

    Returns:
        Typed schema-version-seven status snapshot.
    """
    now: float = time.monotonic() if now_monotonic is None else now_monotonic
    receive_mean: float = (
        sum(receive_to_viewer_ms) / len(receive_to_viewer_ms)
        if receive_to_viewer_ms
        else 0.0
    )
    receive_max: float = max(receive_to_viewer_ms, default=0.0)
    streams: dict[str, StreamStatus] = {
        stream_id: StreamStatus(
            stream_epoch=stream_health.stream_epoch,
            last_sequence=stream_health.last_sequence,
            sample_count=stream_health.sample_count,
            approx_rate_hz=stream_health.approx_rate_hz,
            observed_drops=stream_health.observed_drops,
            last_frame_age_seconds=(
                None
                if stream_health.last_sample_monotonic is None
                else max(0.0, now - stream_health.last_sample_monotonic)
            ),
            local_drops=stream_health.local_drops,
            queue_depth=stream_health.queue_depth,
            reported_rate_hz=stream_health.reported_rate_hz,
        )
        for stream_id, stream_health in health.streams.items()
    }
    return CoordinatorStatus(
        schema_version=STATUS_SCHEMA_VERSION,
        state=health.state,
        session_id=health.session_id,
        node_id=health.node_id,
        stream_epoch=health.stream_epoch,
        last_sequence=health.last_sequence,
        sample_count=health.sample_count,
        keyframe_count=health.keyframe_count,
        last_frame_age_seconds=health.last_frame_age_seconds(now),
        approx_rate_hz=health.approx_rate_hz,
        local_drops=health.local_drops,
        observed_drops=health.observed_drops,
        capture_to_send_ms_mean=health.capture_to_send_ms_mean,
        capture_to_send_ms_max=health.capture_to_send_ms_max,
        receive_to_viewer_ms_mean=receive_mean,
        receive_to_viewer_ms_max=receive_max,
        last_error=health.last_error,
        auto_start=auto_start,
        viewer_recording_id=viewer_recording_id,
        written_at=time.time() if written_at is None else written_at,
        streams=streams,
        capabilities={
            stream_id: CapabilityStatus(
                supported=capability.supported,
                detail=capability.detail,
            )
            for stream_id, capability in health.capabilities.items()
        },
        applied_configuration={
            stream_id: AppliedStreamStatus(
                enabled=configuration.enabled,
                supported=configuration.supported,
                detail=configuration.detail,
            )
            for stream_id, configuration in health.applied_configuration.items()
        },
        thermal_state=health.thermal_state,
        battery_level=health.battery_level,
        recording=RecordingStatus(
            recording_id=health.recording.recording_id,
            active=health.recording.active,
            segment_index=health.recording.segment_index,
            incomplete=health.recording.incomplete,
            detail=health.recording.detail,
        ),
        association_matches=health.association_matches,
        association_video_orphans=health.association_video_orphans,
        association_pose_orphans=health.association_pose_orphans,
        association_video_evictions=health.association_video_evictions,
        association_pose_evictions=health.association_pose_evictions,
        logging_dropped_events=health.logging_dropped_events,
        calibrations={
            stream_id: CalibrationStatus(
                session_id=calibration.session_id,
                stream_epoch=calibration.stream_epoch,
                fx=calibration.intrinsics_fx_fy_cx_cy[0],
                fy=calibration.intrinsics_fx_fy_cx_cy[1],
                cx=calibration.intrinsics_fx_fy_cx_cy[2],
                cy=calibration.intrinsics_fx_fy_cx_cy[3],
                width=calibration.resolution_wh[0],
                height=calibration.resolution_wh[1],
                parent_stream_id=calibration.parent_stream_id,
                parent_from_camera=calibration.parent_from_camera,
                calibration_id=calibration.calibration_id,
            )
            for stream_id, calibration in health.calibrations.items()
        },
    )


class CoordinatorRuntime:
    """Long-lived gRPC, Rerun, discovery, and fanout runtime."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_COORDINATOR_PORT,
        auto_start: bool = False,
    ) -> None:
        """Start the coordinator services and background workers."""
        self.logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun")
        self._stop_event: threading.Event = threading.Event()
        self._close_condition: threading.Condition = threading.Condition()
        self._closing: bool = False
        self._closed: bool = False
        self._worker_threads: list[threading.Thread] = []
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
        self.logger.log_status("Waiting for a V4 sensor node")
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

    def _run_event_loop(self) -> None:
        """Run the coordinator asyncio loop for the process lifetime."""
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _rotate_recording(self, camera_mode: str) -> bool:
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
                    mode: CameraMode = CameraMode(camera_mode)
                    recording_id: str = self.logger.rotate_recording(mode)
                except Exception as error:
                    print(f"warning: viewer rotation failed: {error}", flush=True)
                    return False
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
                LoggingEnvelope(
                    event=event,
                    camera="",
                    control_generation=0,
                    recording_generation=self._logging_generation,
                )
            )

    def _admit_logging(self, event: RerunLogEvent) -> None:
        """Queue one event with its immutable server-captured admission context."""
        with self._logging_boundary:
            self._logging_queue.put(
                LoggingEnvelope(
                    event=event,
                    camera=event.admission_camera,
                    control_generation=event.control_generation,
                    recording_generation=self._logging_generation,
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
        event: RerunLogEvent = envelope.event
        if isinstance(event, CalibrationEvent):
            if self._is_current_logging_generation(envelope):
                self.logger.on_calibration(event)
            return
        camera: CameraMode = CameraMode(envelope.camera)
        self._observe_association_epoch(event.node_id, event.stream_epoch)
        if isinstance(event, VideoSampleEvent):
            if self._is_current_logging_generation(envelope):
                self.logger.log_video(event, camera=camera)
            if camera == ARKIT_CAMERA:
                self.associator.add_video(event)
        elif isinstance(event, PoseSampleEvent):
            if self._is_current_logging_generation(envelope):
                self.logger.log_pose(event)
            backfill: DepthBackfill | None = (
                self.associator.add_pose(event)
                if isinstance(event, ArkitPoseEvent)
                else None
            )
            if (
                backfill is not None
                and self._is_current_logging_generation(envelope)
            ):
                self.logger.log_depth_pinhole(backfill.depth, backfill.pose)
        elif isinstance(event, ImuSampleEvent):
            if self._is_current_logging_generation(envelope):
                self.logger.log_imu(event)
        elif isinstance(event, DepthSampleEvent):
            associated: AssociatedFrame | None = self.associator.add_depth(event)
            expects_pose: bool = camera == ARKIT_CAMERA
            depth_key: tuple[str, int, int] = (
                event.node_id,
                event.stream_epoch,
                event.capture_id,
            )
            if not expects_pose or self._remember_associated_log(
                self._associated_depth_logged,
                depth_key,
            ):
                if self._is_current_logging_generation(envelope):
                    if camera == CameraMode.DUAL:
                        self.logger.log_lidar_depth(event)
                    else:
                        self.logger.log_arkit_depth(
                            event,
                            associated.pose if expects_pose and associated is not None else None,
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
                    if self._is_current_logging_generation(envelope):
                        self.logger.log_confidence(
                            associated.confidence,
                            associated_with_depth=expects_pose,
                        )
        else:
            associated: AssociatedFrame | None = self.associator.add_confidence(event)
            expects_pose = camera == ARKIT_CAMERA
            confidence_key: tuple[str, int, int] = (
                event.node_id,
                event.stream_epoch,
                event.capture_id,
            )
            if associated is not None and self._remember_associated_log(
                self._associated_confidence_logged, confidence_key
            ):
                if self._is_current_logging_generation(envelope):
                    self.logger.log_confidence(event, associated_with_depth=expects_pose)
        self._track_receive(event.receive_monotonic)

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

    def start_capture(self) -> str:
        """Thread-safely request device capture START."""
        future: Future[str] = asyncio.run_coroutine_threadsafe(
            self.server.start_capture(), self.loop
        )
        return future.result(timeout=10.0)

    def stop_capture(self) -> str:
        """Thread-safely request device capture STOP."""
        future: Future[str] = asyncio.run_coroutine_threadsafe(
            self.server.stop_capture(), self.loop
        )
        return future.result(timeout=10.0)

    def request_configuration(
        self,
        imu_enabled: bool,
        depth_enabled: bool,
        confidence_enabled: bool,
    ) -> str:
        """Thread-safely request the fixed V3 stream configuration."""
        streams: dict[str, bool] = build_configuration_request(
            imu_enabled,
            depth_enabled,
            confidence_enabled,
        )
        future: Future[str] = asyncio.run_coroutine_threadsafe(
            self.server.request_configuration(streams),
            self.loop,
        )
        return future.result(timeout=10.0)

    def status_markdown(self) -> str:
        """Render the full node-health summary as Markdown."""
        health: NodeHealth = self.server.health
        age_seconds: float | None = health.last_frame_age_seconds(time.monotonic())
        age_text: str = "—" if age_seconds is None else f"{age_seconds:.1f} s"
        recording_text: str = "inactive"
        if health.recording.active:
            recording_text = (
                f"{health.recording.recording_id or '—'} · segment "
                f"{health.recording.segment_index}"
                f"{' · incomplete' if health.recording.incomplete else ''}"
            )
        return (
            f"**State:** {health.state} · **Session:** {health.session_id or '—'} · "
            f"**Node:** {health.node_id or '—'} ({health.model or '—'}, {health.camera or '—'})  \n"
            f"**Epoch:** {health.stream_epoch} · **Sequence:** {health.last_sequence} · "
            f"**Rate:** {health.approx_rate_hz:.1f} Hz · **Samples/keyframes:** "
            f"{health.sample_count}/{health.keyframe_count} · **Age:** {age_text}  \n"
            f"**Recording:** {recording_text}  \n"
            f"**Drops local/observed:** {health.local_drops}/{health.observed_drops} · "
            f"**Capture→send mean/max:** {health.capture_to_send_ms_mean:.2f}/"
            f"{health.capture_to_send_ms_max:.2f} ms · **Last error:** {health.last_error or '—'}"
        )

    def current_status(self) -> CoordinatorStatus:
        """Return the latest schema-version-seven status snapshot."""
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
            STATUS_FILE.write_text(to_json(self.current_status()))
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
        gr.Markdown("## Device capture")
        with gr.Row():
            capture_start: gr.Button = gr.Button("Start capture", variant="primary")
            capture_stop: gr.Button = gr.Button("Stop capture", interactive=False)
        gr.Markdown("## Optional streams")
        with gr.Row():
            imu_enabled: gr.Checkbox = gr.Checkbox(True, label="IMU")
            depth_enabled: gr.Checkbox = gr.Checkbox(False, label="Depth")
            confidence_enabled: gr.Checkbox = gr.Checkbox(False, label="Confidence")
            apply_configuration: gr.Button = gr.Button("Apply")
        apply_configuration.click(
            fn=runtime.request_configuration,
            inputs=[imu_enabled, depth_enabled, confidence_enabled],
            show_progress="hidden",
            api_name="apply_configuration",
        )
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
        def refresh() -> "tuple[str, gr.Button, gr.Button]":
            """Status text plus truthful button states for reloads/auto-start."""
            capturing: bool = runtime.server.health.state == "streaming"
            return (runtime.status_markdown(), *_set_capturing(capturing))

        timer.tick(
            fn=refresh,
            outputs=[status, capture_start, capture_stop],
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


def main() -> None:
    """Start the web UI, optionally auto-starting via IPHONE_RERUN_AUTO_START.

    ``IPHONE_RERUN_AUTO_START`` enables handshake-triggered capture only for
    the case-insensitive truthy values ``1`` and ``true``; it defaults off.
    """
    runtime: CoordinatorRuntime | None = None
    shutdown: _ShutdownSignalState = _install_sigterm_handler()
    try:
        try:
            auto_start: bool = os.environ.get(
                "IPHONE_RERUN_AUTO_START", ""
            ).lower() in {"1", "true"}
            runtime = CoordinatorRuntime(auto_start=auto_start)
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
    main()
