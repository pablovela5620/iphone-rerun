"""Run the LAN phone control service and loopback Svelte operator UI."""

import asyncio, signal
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import tyro, uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from iphone_rerun.discovery import ServiceAdvertiser
from iphone_rerun.rrd_catalog import CaptureCatalog
from iphone_rerun.rrd_control import CaptureControl, create_app


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def build_ui(control: CaptureControl, *, catalog: CaptureCatalog | None = None) -> FastAPI:
    app: FastAPI = create_app(control.recording_dir, control=control)
    root, lock = Path(__file__).resolve().parents[2], asyncio.Lock()

    @app.get("/catalog")
    async def recordings() -> dict[str, str]:
        if catalog is None:
            return {}
        async with lock:
            for s in list(control.sessions.values()):
                if s.finished and len(s.files) == len(s.node_ids):
                    await asyncio.to_thread(catalog.register, s)
            return {k: catalog.dataset.segment_url(k) for k in catalog.captures()}

    app.mount("/npm", StaticFiles(directory=root / "ios/viewer/npm"))
    app.mount("/", StaticFiles(directory=root / "web/dist", html=True))
    return app


async def run(catalog_url: str | None = None, relay_lan: bool = False) -> None:
    shutdown, loop = asyncio.Event(), asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown.set)
    adv, servers, tasks, sig_task = ServiceAdvertiser(50051), [], [], asyncio.create_task(shutdown.wait())
    try:
        await asyncio.to_thread(adv.register)
        control: CaptureControl = CaptureControl(Path("recordings"), relay_lan=relay_lan)
        catalog: CaptureCatalog | None = CaptureCatalog(control.recording_dir, catalog_url) if catalog_url else None
        servers = [
            _Server(uvicorn.Config(create_app(control.recording_dir, control=control, control_only=True), host="0.0.0.0", port=50051, log_level="warning", timeout_graceful_shutdown=5)),
            _Server(uvicorn.Config(build_ui(control, catalog=catalog), host="127.0.0.1", port=7860, log_level="warning", timeout_graceful_shutdown=5)),
        ]
        tasks = [asyncio.create_task(s.serve()) for s in servers]
        await asyncio.wait([*tasks, sig_task], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for s in servers:
            s.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
        sig_task.cancel()
        await asyncio.gather(sig_task, return_exceptions=True)
        await asyncio.to_thread(adv.unregister)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def main(catalog_url: str | None = None, relay_lan: bool = False) -> None:
    asyncio.run(run(catalog_url=catalog_url, relay_lan=relay_lan))


if __name__ == "__main__":
    tyro.cli(main)
