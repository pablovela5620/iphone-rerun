"""Lifecycle tests for the coordinator application runtime."""

import asyncio
import threading

import pytest

import iphone_rerun.app as app_module
from iphone_rerun.app import CoordinatorRuntime


def test_runtime_close_unregisters_and_stops_server_loop() -> None:
    """Closing the runtime releases discovery, gRPC, and its loop thread."""
    calls: list[str] = []

    class FakeAdvertiser:
        def unregister(self) -> None:
            calls.append("unregister")

    class FakeServer:
        async def stop(self) -> None:
            calls.append("server-stop")

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    runtime.advertiser = FakeAdvertiser()  # type: ignore[assignment]
    runtime.server = FakeServer()  # type: ignore[assignment]
    runtime.loop = asyncio.new_event_loop()
    runtime._stop_event = threading.Event()
    runtime._worker_threads = []
    runtime.thread = threading.Thread(target=runtime.loop.run_forever)
    runtime.thread.start()

    runtime.close()

    assert calls == ["unregister", "server-stop"]
    assert runtime._stop_event.is_set()
    assert not runtime.loop.is_running()
    assert not runtime.thread.is_alive()
    runtime.loop.close()


def test_main_closes_runtime_on_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactive shutdown always invokes the coordinated cleanup path."""
    closed: list[bool] = []

    class FakeRuntime:
        def close(self) -> None:
            closed.append(True)

    class FakeApp(app_module.gr.Blocks):
        def launch(self, **_kwargs: object) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(app_module, "CoordinatorRuntime", FakeRuntime)
    fake_app: FakeApp = object.__new__(FakeApp)
    monkeypatch.setattr(app_module, "build_app", lambda _runtime: fake_app)

    app_module.main()

    assert closed == [True]
