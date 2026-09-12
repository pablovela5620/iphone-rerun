"""Gradio capture controls with the official, continuously mounted Rerun component."""

import asyncio
import html
import os
import signal
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypeAlias

import gradio as gr
import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from gradio_rerun import Rerun
from starlette.background import BackgroundTask

from iphone_rerun.discovery import ServiceAdvertiser
from iphone_rerun.rrd_catalog import CaptureCatalog
from iphone_rerun.rrd_control import CaptureControl, Json, Session, create_app

UiUpdates: TypeAlias = dict[gr.components.Component, gr.components.Component | Json]


def build_ui(control: CaptureControl, *, grpc_port: int = 9876, catalog: CaptureCatalog | None = None) -> FastAPI:
    """Mount one official viewer; update its sources without replacing its canvas."""
    app: FastAPI = create_app(control.recording_dir, control=control)

    catalog_lock: asyncio.Lock = asyncio.Lock()

    @app.api_route("/{service}/{method}", methods=["POST", "OPTIONS"])
    async def proxy(request: Request, service: str, method: str) -> StreamingResponse:
        if service == "rerun.sdk_comms.v1alpha1.MessageProxyService":
            upstream_origin: str = f"http://127.0.0.1:{grpc_port}"
        elif service == "rerun.cloud.v1alpha1.RerunCloudService" and catalog is not None:
            upstream_origin = catalog.url.removeprefix("rerun+").rstrip("/")
        else:
            raise HTTPException(404, "Unknown Rerun service")
        client: httpx.AsyncClient = httpx.AsyncClient(timeout=None)
        upstream: httpx.Request = client.build_request(request.method, f"{upstream_origin}/{service}/{method}", headers={key: value for key, value in request.headers.items() if key.lower() not in {"host", "connection", "content-length"}}, content=request.stream())
        try:
            response: httpx.Response = await client.send(upstream, stream=True)
        except BaseException:
            await client.aclose()
            raise

        async def close() -> None:
            await response.aclose()
            await client.aclose()

        return StreamingResponse(response.aiter_raw(), status_code=response.status_code, headers={key: value for key, value in response.headers.items() if key.lower() not in {"transfer-encoding", "connection"}}, background=BackgroundTask(close))

    with gr.Blocks(title="iPhone Rerun", fill_width=True) as demo:
        gr.Markdown("# iPhone Rerun\nOne local RRD per phone. Optional live preview; phone copies remain after download.")
        status: gr.Markdown = gr.Markdown("Waiting for phones")
        phones: gr.CheckboxGroup = gr.CheckboxGroup(label="Phones (select one to four)", choices=[])
        with gr.Row():
            preview: gr.Checkbox = gr.Checkbox(value=True, label="Live preview")
            confidence: gr.Checkbox = gr.Checkbox(value=False, label="Include confidence")
            start: gr.Button = gr.Button("Start capture", variant="primary", interactive=False)
            stop: gr.Button = gr.Button("Stop capture", interactive=False)
        readiness: gr.Markdown = gr.Markdown(elem_id="capture-readiness")
        gr.Markdown("Bandwidth, drops, file growth, clock uncertainty, and errors are retained in **Recording statistics**.")
        downloads: gr.Markdown = gr.Markdown()
        with gr.Row():
            retry_target: gr.Dropdown = gr.Dropdown(label="Failed download", choices=[], visible=False)
            retry: gr.Button = gr.Button("Retry download", visible=False)
        with gr.Accordion("Delete a verified phone copy", open=False):
            delete_target: gr.Dropdown = gr.Dropdown(label="Phone copy", choices=[])
            delete_confirm: gr.Checkbox = gr.Checkbox(label="Confirm deletion from phone; keep the verified Mac file", value=False)
            delete: gr.Button = gr.Button("Delete phone copy")
        with gr.Row():
            saved_capture: gr.Dropdown = gr.Dropdown(label="Saved capture", choices=[])
            view_saved: gr.Button = gr.Button("View saved capture", interactive=False)
            view_live: gr.Button = gr.Button("View live", interactive=False)
        catalog_status: gr.Markdown = gr.Markdown()
        viewer: Rerun = Rerun(height="700px", streaming=True, elem_id="capture-viewer", show_label=False)
        origin: gr.Textbox = gr.Textbox(value="", visible=False)
        command_result: gr.Textbox = gr.Textbox(visible=False)
        source_key: gr.State = gr.State("")
        proxy_attached: gr.State = gr.State(False)
        initialized: gr.State = gr.State(False)
        timer: gr.Timer = gr.Timer(1.0)

        async def refresh_capture(selection: list[str], current_key: str, attached: bool, has_selection: bool, browser_origin: str | None) -> UiUpdates:
            """Refresh controls while sending viewer values only on source transitions."""
            catalog_error: str = ""
            if catalog is not None:
                async with catalog_lock:
                    for session in list(control.sessions.values()):
                        try:
                            await asyncio.to_thread(catalog.register, session)
                        except (RuntimeError, ValueError, OSError) as error:
                            catalog_error = f"Could not index capture {session.session_id[:8]}: {error}"
            active: Session | None = control.active
            set_selection: bool = active is not None or not has_selection
            if active is not None:
                selection = active.node_ids
                has_selection = True
            elif not has_selection and control.phones:
                selection = list(control.phones)[:4]
                has_selection = True
            choices: list[tuple[str, str]] = []
            rows: list[str] = ["| Phone | State | Clock |", "|---|---|---|"]
            for node in control.phones.values():
                synchronized: bool = node.synchronized
                state: str = "Offline" if node.socket is None else (node.state if synchronized else "Synchronizing")
                label: str = f"{node.name} · {node.node_id[:8]}"
                choices.append((label, node.node_id))
                clock: str = "—" if node.sync is None else f"±{node.sync.uncertainty_ns / 1_000_000:.2f} ms · {time.monotonic() - node.sync_updated:.0f}s"
                rows.append(f"| {html.escape(label)} | {html.escape(state)} | {clock} |")
            blockers: list[str] = []
            if not selection:
                blockers.append("Select at least one phone.")
            elif len(selection) > 4:
                blockers.append("Select no more than four phones.")
            for node_id in selection:
                node = control.phones.get(node_id)
                label = html.escape(f"{node.name} ({node_id[:8]})" if node is not None else node_id[:8])
                if node is None or node.socket is None:
                    blockers.append(f"**{label} is offline.** Open the iPhone app and keep it in the foreground, or uncheck this phone to capture without it.")
                elif not node.synchronized:
                    blockers.append(f"**{label} is synchronizing its clock.** Wait for synchronization before starting.")
                elif not node.ready:
                    blockers.append(f"**{label} is not ready ({html.escape(node.state)}).** Check its capture status and any error shown above.")
            ready: bool = not blockers
            phase: str = "Stopping / downloading verified archives" if active is not None and active.stopping else (f"Capturing {len(active.node_ids)} phone(s)" if active is not None else ("Ready" if ready else "Select ready phones"))
            finished: list[Session] = [s for s in reversed(list(control.sessions.values())) if s.finished]
            latest: Session | None = next((s for s in finished if s.files), None)
            problem: Session | None = active or (finished[0] if finished else None)
            errors: list[str] = [f"{html.escape(n.name)}: {html.escape(n.error)}" for n in control.phones.values() if n.error]
            if problem is not None:
                errors.extend(f"**Incomplete capture — {html.escape(node)}:** {html.escape(error)}" for node, error in problem.failures.items())
                errors.extend(f"**Download {html.escape(node)}:** {html.escape(error)}" for node, error in problem.transfer_errors.items())
            retry_choices: list[tuple[str, str]] = [] if problem is None else [(node[:8], f"{problem.session_id}/{node}") for node in problem.transfer_errors]
            delete_choices: list[tuple[str, str]] = [] if latest is None else [(node[:8], f"{latest.session_id}/{node}") for node in latest.files if node not in latest.phone_deleted]
            links: str = ""
            if latest is not None:
                links = " · ".join([f"[Download {node[:8]} RRD](/sessions/{latest.session_id}/files/{node}.rrd)" for node in latest.files] + [f"[Download viewer layout](/sessions/{latest.session_id}/blueprint.rbl)"])
            updates: UiUpdates = {
                status: f"**{phase}**\n\n" + "\n".join(rows) + ("\n\n" + "\n\n".join(errors) if errors else ""),
                phones: gr.CheckboxGroup(choices=choices, value=selection, interactive=active is None) if set_selection else gr.CheckboxGroup(choices=choices, interactive=True),
                preview: gr.Checkbox(value=active.preview_enabled, interactive=False) if active is not None else gr.Checkbox(interactive=True),
                confidence: gr.Checkbox(value=active.confidence_enabled, interactive=False) if active is not None else gr.Checkbox(interactive=True),
                start: gr.Button(interactive=active is None and ready), stop: gr.Button(interactive=active is not None and not active.stopping),
                downloads: links, initialized: has_selection,
                retry_target: gr.Dropdown(choices=retry_choices, visible=bool(retry_choices)),
                retry: gr.Button(visible=bool(retry_choices)),
                delete_target: gr.Dropdown(choices=delete_choices),
                viewer: gr.skip(), source_key: current_key, proxy_attached: attached,
                saved_capture: gr.Dropdown(choices=[] if catalog is None else catalog.captures(), interactive=active is None),
                view_saved: gr.Button(interactive=active is None and catalog is not None and bool(catalog.captures())),
                view_live: gr.Button(interactive=active is not None and not active.stopping and active.preview_enabled),
                catalog_status: catalog_error,
                readiness: ("Capture is running." if not active.stopping else "Waiting for phones to finish and transfer their recordings.") if active is not None else ("**Ready to start.** All selected phones are connected and synchronized." if ready else "**Cannot start capture:**\n\n" + "\n\n".join(blockers)),
            }
            if browser_origin:
                key: str = ""
                urls: list[str] = []
                if active is not None and not active.stopping and active.preview_enabled:
                    key = "live:" + active.session_id
                    urls = [f"{browser_origin}/sessions/{active.session_id}/live-layout.rrd"]
                    if not attached:
                        urls.append(f"rerun+{browser_origin}/proxy")
                        attached = True
                if key and key != current_key:
                    updates.update({viewer: urls, source_key: key, proxy_attached: attached})
            return updates

        async def open_saved(session_id: str | None, browser_origin: str) -> list[str]:
            if catalog is None or session_id is None:
                raise gr.Error("Select a saved capture")
            if control.active is not None:
                raise gr.Error("Stop capture before opening a saved recording")
            return [await asyncio.to_thread(catalog.recording_url, session_id, browser_origin)]

        async def open_live(browser_origin: str) -> list[str]:
            active: Session | None = control.active
            if active is None or active.stopping or not active.preview_enabled:
                raise gr.Error("No live preview is running")
            return [f"{browser_origin}/sessions/{active.session_id}/live-layout.rrd"]

        async def start_capture(selection: list[str], send_preview: bool, send_confidence: bool) -> str:
            try:
                result = await control.start({"node_ids": selection, "preview_enabled": send_preview, "confidence_enabled": send_confidence})
            except HTTPException as error:
                raise gr.Error(str(error.detail)) from error
            return str(result["session_id"])

        async def stop_capture() -> str:
            try:
                result = await control.stop()
            except HTTPException as error:
                raise gr.Error(str(error.detail)) from error
            return str(result["session_id"])

        async def retry_download(target: str | None) -> str:
            if not target:
                raise gr.Error("Select a failed download")
            session_id, node_id = target.split("/", 1)
            try:
                await control.retry_download(session_id, node_id)
            except HTTPException as error:
                raise gr.Error(str(error.detail)) from error
            return "Retry requested"

        async def delete_phone_copy(target: str | None, confirmed: bool) -> str:
            if not target or not confirmed:
                raise gr.Error("Select a phone copy and confirm its deletion")
            session_id, node_id = target.split("/", 1)
            try:
                await control.delete_phone_copy(session_id, node_id)
            except HTTPException as error:
                raise gr.Error(str(error.detail)) from error
            return "Deletion requested"

        # Rerun 0.37.1 can queue open() while an idle canvas is asleep.
        # Focus once after a source change to wake it without remounting or scrolling.
        focus_viewer: str = "() => { requestAnimationFrame(() => document.querySelector('#capture-viewer canvas')?.focus({preventScroll: true})); }"
        source_key.change(fn=None, js=focus_viewer)
        inputs: list[gr.components.Component] = [phones, source_key, proxy_attached, initialized, origin]
        outputs: list[gr.components.Component] = [status, phones, preview, confidence, start, stop, downloads, initialized, retry_target, retry, delete_target, viewer, source_key, proxy_attached, saved_capture, view_saved, view_live, catalog_status, readiness]
        demo.load(fn=None, js="() => window.location.origin", outputs=[origin]).then(refresh_capture, inputs=inputs, outputs=outputs, api_name="refresh_capture")
        timer.tick(refresh_capture, inputs=inputs, outputs=outputs, api_name=False, show_progress="hidden")
        start.click(start_capture, inputs=[phones, preview, confidence], outputs=[command_result], api_name="start_capture").then(refresh_capture, inputs=inputs, outputs=outputs, api_name=False)
        stop.click(stop_capture, outputs=[command_result], api_name="stop_capture").then(refresh_capture, inputs=inputs, outputs=outputs, api_name=False)
        view_saved.click(open_saved, inputs=[saved_capture, origin], outputs=[viewer], api_name="view_saved").then(fn=None, js=focus_viewer)
        view_live.click(open_live, inputs=[origin], outputs=[viewer], api_name="view_live").then(fn=None, js=focus_viewer)
        retry.click(retry_download, inputs=[retry_target], outputs=[command_result], api_name="retry_download")
        delete.click(delete_phone_copy, inputs=[delete_target, delete_confirm], outputs=[command_result], api_name="delete_phone_copy")
    return gr.mount_gradio_app(app, demo, path="/", show_error=True)


class PreviewProxy:
    """Own the SDK's standalone disposable proxy without an empty recording."""

    def __init__(self, port: int = 9876) -> None:
        self.port: int = port
        self.process: asyncio.subprocess.Process | None = None

    async def stop(self) -> None:
        """Close only this coordinator's child process."""
        if self.process is not None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.process.wait(), timeout=5.0)
            except TimeoutError:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await self.process.wait()
        self.process = None

    async def restart(self) -> None:
        """Start the owned proxy once for this coordinator process."""
        await self.stop()
        executable: Path = Path(sys.executable).parent / "rerun"
        environment: dict[str, str] = dict(os.environ)
        environment.setdefault("RERUN_FLUSH_TICK_SECS", "0.008")
        self.process = await asyncio.create_subprocess_exec(str(executable), "--serve-grpc", "--port", str(self.port), "--bind", "0.0.0.0", "--server-memory-limit", "512MiB", start_new_session=True, env=environment)
        deadline: float = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            if self.process.returncode is not None:
                raise RuntimeError("Rerun preview proxy failed to start")
            try:
                connection: tuple[asyncio.StreamReader, asyncio.StreamWriter] = await asyncio.open_connection("127.0.0.1", self.port)
                connection[1].close()
                await connection[1].wait_closed()
                return
            except OSError:
                await asyncio.sleep(0.05)
        raise RuntimeError("Rerun preview proxy did not become ready")


class CoordinatedServer(uvicorn.Server):
    """Leave process signals to the owner of both HTTP servers."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def run(grpc_port: int = 9876, catalog_url: str = "rerun+http://127.0.0.1:9988") -> None:
    """Host LAN control separately from the loopback-only operator UI."""
    shutdown: asyncio.Event = asyncio.Event()
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, shutdown.set)
    advertiser: ServiceAdvertiser = ServiceAdvertiser(50051)
    proxy: PreviewProxy = PreviewProxy(grpc_port)
    catalog: CaptureCatalog | None = None
    servers: list[CoordinatedServer] = []
    tasks: list[asyncio.Task[None]] = []
    signal_task: asyncio.Task[bool] = asyncio.create_task(shutdown.wait())
    try:
        host: str = await asyncio.to_thread(advertiser.register)
        await proxy.restart()
        control: CaptureControl = CaptureControl(Path("recordings"), f"rerun+http://{host}:{grpc_port}/proxy")
        catalog = CaptureCatalog(control.recording_dir, catalog_url)
        servers = [
            CoordinatedServer(uvicorn.Config(create_app(control.recording_dir, control=control, control_only=True), host="0.0.0.0", port=50051, log_level="warning", timeout_graceful_shutdown=5)),
            CoordinatedServer(uvicorn.Config(build_ui(control, grpc_port=grpc_port, catalog=catalog), host="127.0.0.1", port=7860, log_level="warning", timeout_graceful_shutdown=5)),
        ]
        tasks = [asyncio.create_task(server.serve()) for server in servers]
        await asyncio.wait([*tasks, signal_task], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
        signal_task.cancel()
        await asyncio.gather(signal_task, return_exceptions=True)
        await proxy.stop()
        await asyncio.to_thread(advertiser.unregister)
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)


if __name__ == "__main__":
    asyncio.run(run())
