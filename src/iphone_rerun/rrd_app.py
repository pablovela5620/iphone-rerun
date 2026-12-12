"""Loopback Svelte operator UI and LAN control service."""

import asyncio
import signal
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from iphone_rerun.discovery import ServiceAdvertiser
from iphone_rerun.rrd_catalog import CaptureCatalog
from iphone_rerun.rrd_control import CaptureControl, create_app

def build_ui(control: CaptureControl, *, catalog: CaptureCatalog | None = None) -> FastAPI:
    """Only the operator can initiate capture and replay."""
    app: FastAPI = create_app(control.recording_dir, control=control)
    root: Path = Path(__file__).resolve().parents[2]
    lock: asyncio.Lock = asyncio.Lock()

    @app.get("/catalog")
    async def recordings() -> dict[str, str]:
        if catalog is None:
            return {}
        async with lock:
            for session in list(control.sessions.values()):
                if session.finished and len(session.files) == len(session.node_ids):
                    await asyncio.to_thread(catalog.register, session)
            return {key: catalog.dataset.segment_url(key) for key in catalog.captures()}

    app.mount("/npm", StaticFiles(directory=root / "ios/viewer/npm"))
    app.mount("/", StaticFiles(directory=root / "web/dist", html=True))
    return app


class CoordinatedServer(uvicorn.Server):
    """Leave process signals to the owner of both HTTP servers."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def run(catalog_url: str | None = None, relay_lan: bool = False) -> None:
    """Host LAN control separately from the loopback-only operator UI."""
    shutdown: asyncio.Event = asyncio.Event()
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, shutdown.set)
    advertiser: ServiceAdvertiser = ServiceAdvertiser(50051)
    catalog: CaptureCatalog | None = None
    servers: list[CoordinatedServer] = []
    tasks: list[asyncio.Task[None]] = []
    signal_task: asyncio.Task[bool] = asyncio.create_task(shutdown.wait())
    try:
        await asyncio.to_thread(advertiser.register)
        control: CaptureControl = CaptureControl(Path("recordings"), relay_lan=relay_lan)
        if catalog_url:
            catalog = CaptureCatalog(control.recording_dir, catalog_url)
        servers = [
            CoordinatedServer(uvicorn.Config(create_app(control.recording_dir, control=control, control_only=True), host="0.0.0.0", port=50051, log_level="warning", timeout_graceful_shutdown=5)),
            CoordinatedServer(uvicorn.Config(build_ui(control, catalog=catalog), host="127.0.0.1", port=7860, log_level="warning", timeout_graceful_shutdown=5)),
        ]
        tasks = [asyncio.create_task(server.serve()) for server in servers]
        await asyncio.wait([*tasks, signal_task], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
        signal_task.cancel()
        await asyncio.gather(signal_task, return_exceptions=True)
        await asyncio.to_thread(advertiser.unregister)
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)


if __name__ == "__main__":
    asyncio.run(run())
