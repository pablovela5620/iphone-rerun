"""Gradio application embedding a live Rerun video viewer."""

import asyncio
import json
import os
import queue
import threading
import time
from collections.abc import Generator
from concurrent.futures import Future
from pathlib import Path
from typing import Final

import gradio as gr
import gradio_rerun

from iphone_rerun.discovery import SERVICE_TYPE, ServiceAdvertiser
from iphone_rerun.ingest import IngestServer, IngestState
from iphone_rerun.protocol import DEFAULT_INGEST_PORT
from iphone_rerun.rerun_stream import VideoLogger

STATUS_FILE: Final[Path] = Path("/tmp/iphone-rerun-status.json")
"""Machine-readable ingest state, rewritten every second for automation."""

VIEWER_QUEUE_MAX_CHUNKS: Final[int] = 256
"""Bound on buffered chunks per browser session (~25 s of drains)."""

VIEWER_STALL_LIMIT: Final[int] = 100
"""Consecutive full-queue chunks (~10 s) before a session is deemed dead."""


class CoordinatorRuntime:
    """Long-lived ingest and Rerun runtime shared by every browser session."""

    def __init__(self) -> None:
        """Create the singleton services and start the ingest listener."""
        self.logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun")
        self.server: IngestServer = IngestServer(
            host="0.0.0.0",
            port=DEFAULT_INGEST_PORT,
            on_sample=self.logger.log_sample,
        )
        self.loop: asyncio.AbstractEventLoop = asyncio.new_event_loop()
        self.thread: threading.Thread = threading.Thread(
            target=self._run_event_loop,
            name="iphone-rerun-ingest",
            daemon=True,
        )
        self.thread.start()
        start_future: Future[None] = asyncio.run_coroutine_threadsafe(
            self.server.start(), self.loop
        )
        start_future.result(timeout=10.0)
        self.advertiser: ServiceAdvertiser = ServiceAdvertiser(port=self.server.port)
        advertised_address: str = self.advertiser.register()
        print(f"advertising {SERVICE_TYPE} on {advertised_address}:{self.server.port}", flush=True)
        self.logger.log_status("Waiting for an H.264 ingest client")
        self._viewer_lock: threading.Lock = threading.Lock()
        self._viewer_queues: dict[int, queue.Queue[bytes]] = {}
        self._viewer_stalls: dict[int, int] = {}
        self._next_viewer_id: int = 0
        threading.Thread(target=self._drain_forever, name="iphone-rerun-drain", daemon=True).start()
        threading.Thread(target=self._write_status_forever, name="iphone-rerun-status", daemon=True).start()

    def _run_event_loop(self) -> None:
        """Run the ingest asyncio loop for the lifetime of the process."""
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _drain_forever(self) -> None:
        """Continuously drain the Rerun binary stream to every subscriber.

        The BinaryStream buffers unboundedly unless read, so this runs even
        with no browser attached (chunks are then discarded). Each browser
        session gets its own bounded queue; a subscriber whose queue stays
        full for many consecutive chunks is treated as dead and evicted,
        which ends its generator.
        """
        while True:
            chunk: bytes = self.logger.drain()
            if not chunk:
                time.sleep(0.05)
                continue
            with self._viewer_lock:
                subscribers: list[tuple[int, queue.Queue[bytes]]] = list(
                    self._viewer_queues.items()
                )
            dead_ids: list[int] = []
            for viewer_id, viewer_queue in subscribers:
                try:
                    viewer_queue.put_nowait(chunk)
                    self._viewer_stalls[viewer_id] = 0
                except queue.Full:
                    stalls: int = self._viewer_stalls.get(viewer_id, 0) + 1
                    self._viewer_stalls[viewer_id] = stalls
                    if stalls > VIEWER_STALL_LIMIT:
                        dead_ids.append(viewer_id)
            if dead_ids:
                with self._viewer_lock:
                    for viewer_id in dead_ids:
                        self._viewer_queues.pop(viewer_id, None)
                        self._viewer_stalls.pop(viewer_id, None)

    def subscribe_viewer(self) -> tuple[int, "queue.Queue[bytes]"]:
        """Register one browser session as a chunk consumer.

        Returns:
            Subscriber id and its bounded chunk queue.
        """
        viewer_queue: queue.Queue[bytes] = queue.Queue(maxsize=VIEWER_QUEUE_MAX_CHUNKS)
        with self._viewer_lock:
            viewer_id: int = self._next_viewer_id
            self._next_viewer_id += 1
            self._viewer_queues[viewer_id] = viewer_queue
            self._viewer_stalls[viewer_id] = 0
        return viewer_id, viewer_queue

    def stream_chunks(self) -> Generator[bytes, None, None]:
        """Yield serialized RRD chunks for one streaming Gradio session.

        Must run with concurrency_limit=None: gradio's default of one
        concurrent run per event listener would let a single never-ending
        session block every later page load in the queue forever.

        Yields:
            Non-empty serialized RRD chunks.
        """
        viewer_id: int
        viewer_queue: queue.Queue[bytes]
        viewer_id, viewer_queue = self.subscribe_viewer()
        while True:
            with self._viewer_lock:
                evicted: bool = viewer_id not in self._viewer_queues
            if evicted:
                return
            try:
                yield viewer_queue.get(timeout=1.0)
            except queue.Empty:
                continue

    def status_markdown(self) -> str:
        """Render the latest ingest state as Markdown.

        Returns:
            Compact human-readable ingest status.
        """
        state: IngestState = self.server.state
        age_seconds: float | None = state.last_frame_age_seconds(time.monotonic())
        age_text: str = "—" if age_seconds is None else f"{age_seconds:.1f}"
        device_text: str = state.device_id or "—"
        error_text: str = state.last_error or "—"
        return (
            f"**Connected:** {state.connected} · **Device:** {device_text} · "
            f"**Samples:** {state.sample_count} · **Keyframes:** {state.keyframe_count} · "
            f"**Last-frame age:** {age_text} s · **Last error:** {error_text}"
        )

    def _write_status_forever(self) -> None:
        """Dump ingest state to STATUS_FILE every second for automation."""
        while True:
            state: IngestState = self.server.state
            age_seconds: float | None = state.last_frame_age_seconds(time.monotonic())
            payload: dict[str, object] = {
                "connected": state.connected,
                "device_id": state.device_id,
                "sample_count": state.sample_count,
                "keyframe_count": state.keyframe_count,
                "last_frame_age_seconds": age_seconds,
                "last_error": state.last_error,
                "written_at": time.time(),
            }
            STATUS_FILE.write_text(json.dumps(payload))
            time.sleep(1.0)


def build_app(runtime: CoordinatorRuntime) -> gr.Blocks:
    """Build the Gradio interface over a running coordinator runtime.

    Args:
        runtime: Started runtime owning ingest, Rerun, and discovery.

    Returns:
        Configured Gradio Blocks application.
    """
    blocks: gr.Blocks
    with gr.Blocks(title="iPhone Rerun") as blocks:
        gr.Markdown("# iPhone Rerun")
        status: gr.Markdown = gr.Markdown(runtime.status_markdown())
        viewer: gradio_rerun.Rerun = gradio_rerun.Rerun(streaming=True, height=640)
        timer: gr.Timer = gr.Timer(1.0)
        blocks.load(
            fn=runtime.stream_chunks,
            outputs=viewer,
            show_progress="hidden",
            concurrency_limit=None,
        )
        timer.tick(
            fn=runtime.status_markdown,
            outputs=status,
            show_progress="hidden",
        )
    return blocks


def main() -> None:
    """Start the coordinator runtime and launch the web UI."""
    runtime: CoordinatorRuntime = CoordinatorRuntime()
    app: gr.Blocks = build_app(runtime)
    server_port: int = int(os.environ.get("IPHONE_RERUN_UI_PORT", "7861"))
    app.launch(
        server_name="0.0.0.0",
        server_port=server_port,
        show_error=True,
    )


if __name__ == "__main__":
    main()
