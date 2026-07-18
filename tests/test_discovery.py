"""Tests for supervised OS-daemon mDNS registration."""

import sys
import threading
import time
from typing import Any

import pytest

import iphone_rerun.discovery as discovery
from iphone_rerun.discovery import SERVICE_NAME, SERVICE_TYPE, ServiceAdvertiser


def test_registration_command_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert discovery.registration_command(50051) == [
        "dns-sd", "-R", SERVICE_NAME, SERVICE_TYPE, "local", "50051"
    ]


def test_registration_command_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(discovery.shutil, "which", lambda _name: "/usr/bin/avahi-publish")
    assert discovery.registration_command(50051) == [
        "avahi-publish", "-s", SERVICE_NAME, SERVICE_TYPE, "50051"
    ]


def test_missing_linux_tool_has_production_diagnostic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(discovery.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="avahi-utils.*avahi-daemon.*IPHONE_RERUN_NO_ADVERTISE=1"):
        discovery.registration_command(50051)


def test_registration_command_rejects_unsupported_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(RuntimeError, match="no supported mDNS"):
        discovery.registration_command(50051)


def test_no_advertise_is_explicit_and_does_not_spawn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("IPHONE_RERUN_NO_ADVERTISE", "1")
    monkeypatch.setattr(discovery.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("spawned"))
    ServiceAdvertiser(port=59999).register()
    assert "mDNS advertising DISABLED (synthetic/CI mode)" in capsys.readouterr().out


def test_advertiser_respawns_after_unexpected_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IPHONE_RERUN_NO_ADVERTISE", raising=False)
    monkeypatch.setattr(discovery, "registration_command", lambda _port: ["sleep", "30"])
    monkeypatch.setattr(discovery, "RESPAWN_DELAY_SECONDS", 0.01)
    advertiser: ServiceAdvertiser = ServiceAdvertiser(port=59999)
    advertiser.register()
    first = advertiser._process
    assert first is not None
    first.kill()
    deadline: float = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        current = advertiser._process
        if current is not None and current.pid != first.pid and current.poll() is None:
            break
        time.sleep(0.05)
    else:
        pytest.fail("registration child was not respawned")
    advertiser.unregister()
    assert advertiser._process is None


def test_unregister_terminates_child_spawned_during_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping during Popen cannot orphan the replacement advertiser."""
    spawn_started: threading.Event = threading.Event()
    release_spawn: threading.Event = threading.Event()
    processes: list[Any] = []

    class FakeProcess:
        @classmethod
        def __class_getitem__(cls, _item: object) -> type["FakeProcess"]:
            return cls

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.exited: threading.Event = threading.Event()
            self.terminated: bool = False
            self.returncode: int | None = None
            processes.append(self)
            if len(processes) == 2:
                spawn_started.set()
                assert release_spawn.wait(timeout=1.0)

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            assert self.exited.wait(timeout=timeout)
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15
            self.exited.set()

        def crash(self) -> None:
            self.returncode = 1
            self.exited.set()

    monkeypatch.delenv("IPHONE_RERUN_NO_ADVERTISE", raising=False)
    monkeypatch.setattr(discovery, "registration_command", lambda _port: ["fake-mdns"])
    monkeypatch.setattr(discovery, "RESPAWN_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(discovery.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(discovery.subprocess, "run", lambda *_args, **_kwargs: None)
    advertiser: ServiceAdvertiser = ServiceAdvertiser(port=59999)
    advertiser.register()
    processes[0].crash()
    assert spawn_started.wait(timeout=1.0)

    unregister_thread: threading.Thread = threading.Thread(target=advertiser.unregister)
    unregister_thread.start()
    time.sleep(0.01)
    release_spawn.set()
    unregister_thread.join(timeout=1.0)

    assert not unregister_thread.is_alive()
    assert len(processes) == 2
    assert processes[1].terminated
    assert advertiser._process is None
    assert advertiser._monitor is not None
    assert not advertiser._monitor.is_alive()


def test_local_ip_address_is_dotted_quad() -> None:
    parts: list[str] = discovery.local_ip_address().split(".")
    assert len(parts) == 4
    assert all(0 <= int(part) <= 255 for part in parts)
