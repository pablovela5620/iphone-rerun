"""Gradio coordinator application with capture and viewer controls."""

import asyncio
import os
import threading
import time
from _thread import LockType
from collections import deque
from collections.abc import Generator
from concurrent.futures import Future
from pathlib import Path
from typing import Final

import gradio as gr
import gradio_rerun
from serde.json import to_json

from iphone_rerun.association import FrameAssociator
from iphone_rerun.discovery import SERVICE_TYPE, ServiceAdvertiser
from iphone_rerun.fanout import ChunkFanout, stream_from
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.samples import (
    AssociatedFrame,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.server import DEFAULT_COORDINATOR_PORT, CoordinatorServer, NodeHealth
from iphone_rerun.status import (
    AppliedStreamStatus,
    CapabilityStatus,
    CoordinatorStatus,
    StreamStatus,
    ThermalStatus,
)
from iphone_rerun.v1 import capability_pb2

STATUS_FILE: Final[Path] = Path("/tmp/iphone-rerun-status.json")
STATUS_SCHEMA_VERSION: Final[int] = 3
LATENCY_WINDOW: Final[int] = 120
# Cross-language capture-mode contract with Swift CaptureMode.cameraName.
ARKIT_CAMERA: Final[str] = "arkit-rgb"


def build_status(
    health: NodeHealth,
    auto_start: bool,
    receive_to_viewer_ms: list[float],
    now_monotonic: float | None = None,
    written_at: float | None = None,
) -> CoordinatorStatus:
    """Build the complete automation status document.

    Args:
        health: Latest derived node health snapshot.
        auto_start: Whether handshake-triggered capture is enabled.
        receive_to_viewer_ms: Recent handoff latency approximations.
        now_monotonic: Override coordinator monotonic time for tests.
        written_at: Override Unix write time for tests.

    Returns:
        Typed schema-version-three status snapshot.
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
    thermal_names: dict[int, ThermalStatus] = {
        capability_pb2.THERMAL_STATE_NOMINAL: "nominal",
        capability_pb2.THERMAL_STATE_FAIR: "fair",
        capability_pb2.THERMAL_STATE_SERIOUS: "serious",
        capability_pb2.THERMAL_STATE_CRITICAL: "critical",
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
        thermal_state=thermal_names.get(health.thermal_state, "unspecified"),
        battery_level=health.battery_level,
        association_matches=health.association_matches,
        association_video_orphans=health.association_video_orphans,
        association_pose_orphans=health.association_pose_orphans,
        association_video_evictions=health.association_video_evictions,
        association_pose_evictions=health.association_pose_evictions,
    )


class CoordinatorRuntime:
    """Long-lived gRPC, Rerun, discovery, and fanout runtime."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_COORDINATOR_PORT,
        auto_start: bool = True,
    ) -> None:
        """Start the coordinator services and background workers."""
        self.logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun")
        self._stop_event: threading.Event = threading.Event()
        self._worker_threads: list[threading.Thread] = []
        self._latency_lock: LockType = threading.Lock()
        self._pending_receive_times: deque[float] = deque()
        self._receive_to_viewer_ms: deque[float] = deque(maxlen=LATENCY_WINDOW)
        self.associator: FrameAssociator = FrameAssociator()
        self._associated_depth_logged: set[tuple[str, int, int]] = set()
        self._associated_confidence_logged: set[tuple[str, int, int]] = set()
        self.server: CoordinatorServer = CoordinatorServer(
            host=host,
            port=port,
            on_sample=self._on_video,
            on_pose=self._on_pose,
            on_imu=self._on_imu,
            on_depth=self._on_depth,
            on_confidence=self._on_confidence,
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
        self.logger.log_status("Waiting for a V3 sensor node")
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
        self._worker_threads.extend((drain_thread, status_thread))
        drain_thread.start()
        status_thread.start()

    def _run_event_loop(self) -> None:
        """Run the coordinator asyncio loop for the process lifetime."""
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _on_video(self, event: VideoSampleEvent) -> None:
        """Log accepted video immediately, then update ARKit accounting."""
        expects_pose: bool = self.server.camera == ARKIT_CAMERA
        self.logger.log_video(event, camera=self.server.camera)
        if expects_pose:
            self.associator.add_video(event)
            self.server.record_association_stats(self.associator.snapshot())
        self._track_receive(event.receive_monotonic)

    def _on_pose(self, event: PoseSampleEvent) -> None:
        """Log accepted pose immediately, then update ARKit accounting."""
        self.logger.log_pose(event)
        self.associator.add_pose(event)
        match: AssociatedFrame | None = self.associator.last_match
        key: tuple[str, int, int] = (event.node_id, event.stream_epoch, event.capture_id)
        if (
            match is not None
            and match.pose is event
            and match.depth is not None
            and key not in self._associated_depth_logged
        ):
            self.logger.log_depth(match.depth, associated_with_pose=True)
            self._associated_depth_logged.add(key)
        if (
            match is not None
            and match.pose is event
            and match.confidence is not None
            and key not in self._associated_confidence_logged
        ):
            self.logger.log_confidence(match.confidence, associated_with_depth=True)
            self._associated_confidence_logged.add(key)
        self.server.record_association_stats(self.associator.snapshot())
        self._track_receive(event.receive_monotonic)

    def _on_imu(self, event: ImuSampleEvent) -> None:
        """Log accepted IMU independently of video pacing."""
        self.logger.log_imu(event)
        self._track_receive(event.receive_monotonic)

    def _on_depth(self, event: DepthSampleEvent) -> None:
        """Log depth under the camera only when an exact pose is present."""
        self.associator.add_depth(event)
        match: AssociatedFrame | None = self.associator.last_match
        associated: bool = (
            match is not None
            and match.pose is not None
            and match.depth is event
            and match.pose.node_id == event.node_id
            and match.pose.stream_epoch == event.stream_epoch
            and match.pose.capture_id == event.capture_id
        )
        self.logger.log_depth(event, associated_with_pose=associated)
        if associated:
            self._associated_depth_logged.add(
                (event.node_id, event.stream_epoch, event.capture_id)
            )
        self._track_receive(event.receive_monotonic)

    def _on_confidence(self, event: ConfidenceSampleEvent) -> None:
        """Log confidence under the camera only with exact-key depth."""
        self.associator.add_confidence(event)
        match: AssociatedFrame | None = self.associator.last_match
        associated: bool = (
            match is not None
            and match.depth is not None
            and match.confidence is event
            and match.depth.node_id == event.node_id
            and match.depth.stream_epoch == event.stream_epoch
            and match.depth.capture_id == event.capture_id
        )
        self.logger.log_confidence(event, associated_with_depth=associated)
        if associated:
            self._associated_confidence_logged.add(
                (event.node_id, event.stream_epoch, event.capture_id)
            )
        self._track_receive(event.receive_monotonic)

    def _track_receive(self, receive_monotonic: float) -> None:
        """Queue one independently logged sample for handoff-latency tracking."""
        with self._latency_lock:
            self._pending_receive_times.append(receive_monotonic)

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
                if self._pending_receive_times:
                    oldest: float = self._pending_receive_times[0]
                    self._pending_receive_times.clear()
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
        future: Future[str] = asyncio.run_coroutine_threadsafe(
            self.server.request_configuration(
                {
                    "video/arkit": True,
                    "pose/arkit": True,
                    "imu/motion": imu_enabled,
                    "depth/arkit": depth_enabled,
                    "confidence/arkit": confidence_enabled,
                }
            ),
            self.loop,
        )
        return future.result(timeout=10.0)

    def status_markdown(self) -> str:
        """Render the full node-health summary as Markdown."""
        health: NodeHealth = self.server.health
        age_seconds: float | None = health.last_frame_age_seconds(time.monotonic())
        age_text: str = "—" if age_seconds is None else f"{age_seconds:.1f} s"
        return (
            f"**State:** {health.state} · **Session:** {health.session_id or '—'} · "
            f"**Node:** {health.node_id or '—'} ({health.model or '—'}, {health.camera or '—'})  \n"
            f"**Epoch:** {health.stream_epoch} · **Sequence:** {health.last_sequence} · "
            f"**Rate:** {health.approx_rate_hz:.1f} Hz · **Samples/keyframes:** "
            f"{health.sample_count}/{health.keyframe_count} · **Age:** {age_text}  \n"
            f"**Drops local/observed:** {health.local_drops}/{health.observed_drops} · "
            f"**Capture→send mean/max:** {health.capture_to_send_ms_mean:.2f}/"
            f"{health.capture_to_send_ms_max:.2f} ms · **Last error:** {health.last_error or '—'}"
        )

    def current_status(self) -> CoordinatorStatus:
        """Return the latest schema-version-three status snapshot."""
        with self._latency_lock:
            receive_latencies: list[float] = list(self._receive_to_viewer_ms)
        return build_status(
            health=self.server.health,
            auto_start=self.server.auto_start,
            receive_to_viewer_ms=receive_latencies,
        )

    def _write_status_forever(self) -> None:
        """Rewrite the machine-readable status file once per second."""
        while not self._stop_event.is_set():
            STATUS_FILE.write_text(to_json(self.current_status()))
            self._stop_event.wait(1.0)

    def close(self) -> None:
        """Release discovery, gRPC, event-loop, and worker resources."""
        if self._stop_event.is_set():
            return
        self._stop_event.set()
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


def _set_watching(active: bool) -> "tuple[gr.Button, gr.Button]":
    """Return watch-button interactivity for the given viewer state.

    Args:
        active: Whether a viewer stream is running.

    Returns:
        Updated (watch_start, watch_stop) button states.
    """
    return gr.Button(interactive=not active), gr.Button(interactive=active)


def build_app(runtime: CoordinatorRuntime) -> gr.Blocks:
    """Build capture controls and independently cancellable viewer controls."""
    blocks: gr.Blocks
    with gr.Blocks(title="iPhone Rerun") as blocks:
        gr.Markdown("# iPhone Rerun")
        status: gr.Markdown = gr.Markdown(runtime.status_markdown())
        gr.Markdown("## Device capture")
        with gr.Row():
            capture_start: gr.Button = gr.Button("Start capture", variant="primary")
            capture_stop: gr.Button = gr.Button("Stop capture")
        capture_start.click(fn=runtime.start_capture, show_progress="hidden")
        capture_stop.click(fn=runtime.stop_capture, show_progress="hidden")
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
        gr.Markdown("## Viewer")
        with gr.Row():
            watch_start: gr.Button = gr.Button("Watch live", variant="primary")
            watch_stop: gr.Button = gr.Button("Stop watching", interactive=False)
        viewer: gradio_rerun.Rerun = gradio_rerun.Rerun(streaming=True, height=640)
        timer: gr.Timer = gr.Timer(1.0)
        start_event = watch_start.click(
            fn=lambda: _set_watching(True),
            outputs=[watch_start, watch_stop],
            show_progress="hidden",
        ).then(
            fn=runtime.stream_chunks,
            outputs=viewer,
            show_progress="hidden",
            concurrency_limit=None,
        )
        watch_stop.click(
            fn=lambda: _set_watching(False),
            outputs=[watch_start, watch_stop],
            show_progress="hidden",
            cancels=[start_event],
        )
        timer.tick(fn=runtime.status_markdown, outputs=status, show_progress="hidden")
    return blocks


def main() -> None:
    """Start the process runtime and launch the web UI."""
    runtime: CoordinatorRuntime | None = None
    try:
        runtime = CoordinatorRuntime()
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
