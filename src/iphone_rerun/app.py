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
"""Bound on buffered viewer chunks (~25 s of drains); oldest are dropped."""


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
        self._viewer_queue: queue.Queue[bytes] | None = None
        threading.Thread(target=self._drain_forever, name="iphone-rerun-drain", daemon=True).start()
        threading.Thread(target=self._write_status_forever, name="iphone-rerun-status", daemon=True).start()

    def _run_event_loop(self) -> None:
        """Run the ingest asyncio loop for the lifetime of the process."""
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _drain_forever(self) -> None:
        """Continuously drain the Rerun binary stream.

        The BinaryStream buffers unboundedly unless read, so this runs even
        with no browser attached (chunks are then discarded). The most recent
        subscriber receives chunks through a bounded drop-oldest queue.
        """
        while True:
            chunk: bytes = self.logger.drain()
            if not chunk:
                time.sleep(0.05)
                continue
            with self._viewer_lock:
                viewer_queue: queue.Queue[bytes] | None = self._viewer_queue
            if viewer_queue is None:
                continue
            while True:
                try:
                    viewer_queue.put_nowait(chunk)
                    break
                except queue.Full:
                    try:
                        viewer_queue.get_nowait()
                    except queue.Empty:
                        pass

    def subscribe_viewer(self) -> "queue.Queue[bytes]":
        """Attach the newest browser session as the sole chunk consumer.

        Returns:
            Bounded queue receiving serialized RRD chunks.
        """
        viewer_queue: queue.Queue[bytes] = queue.Queue(maxsize=VIEWER_QUEUE_MAX_CHUNKS)
        with self._viewer_lock:
            self._viewer_queue = viewer_queue
        return viewer_queue

    def stream_chunks(self) -> Generator[bytes, None, None]:
        """Yield serialized RRD chunks for a streaming Gradio output.

        Yields:
            Non-empty serialized RRD chunks.
        """
        viewer_queue: queue.Queue[bytes] = self.subscribe_viewer()
        while True:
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
