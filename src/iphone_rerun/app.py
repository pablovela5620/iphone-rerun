"""Gradio application embedding a live Rerun video viewer."""

import asyncio
import json
import os
import threading
import time
from collections.abc import Generator
from concurrent.futures import Future
from pathlib import Path

import gradio as gr
import gradio_rerun

STATUS_FILE: Path = Path("/tmp/iphone-rerun-status.json")
"""Machine-readable ingest state, rewritten every second for automation."""

from iphone_rerun.discovery import ServiceAdvertiser
from iphone_rerun.ingest import IngestServer, IngestState
from iphone_rerun.rerun_stream import VideoLogger


class CoordinatorRuntime:
    """Long-lived ingest and Rerun runtime shared by every browser session."""

    def __init__(self) -> None:
        """Create the singleton services and start the ingest listener."""
        self.logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun")
        self.server: IngestServer = IngestServer(
            host="0.0.0.0",
            port=9911,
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
        self.advertiser: ServiceAdvertiser = ServiceAdvertiser(port=9911)
        advertised_address: str = self.advertiser.register()
        print(f"advertising _iphone-rerun._tcp on {advertised_address}:9911", flush=True)
        self.logger.log_status("Waiting for an H.264 ingest client")
        self.status_thread: threading.Thread = threading.Thread(
            target=self._write_status_forever,
            name="iphone-rerun-status",
            daemon=True,
        )
        self.status_thread.start()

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

    def _run_event_loop(self) -> None:
        """Run the ingest asyncio loop for the lifetime of the process."""
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def stream_chunks(self) -> Generator[bytes, None, None]:
        """Yield serialized RRD chunks for a streaming Gradio output.

        Yields:
            Non-empty serialized RRD chunks.
        """
        while True:
            chunk: bytes = self.logger.drain()
            if chunk:
                yield chunk
            time.sleep(0.1)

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


runtime: CoordinatorRuntime = CoordinatorRuntime()


def build_app() -> gr.Blocks:
    """Build the shared-runtime Gradio interface.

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


app: gr.Blocks = build_app()


def main() -> None:
    """Launch the web UI on all interfaces."""
    server_port: int = int(os.environ.get("IPHONE_RERUN_UI_PORT", "7861"))
    app.launch(
        server_name="0.0.0.0",
        server_port=server_port,
        show_error=True,
    )


if __name__ == "__main__":
    main()
