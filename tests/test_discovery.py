"""Tests for supervised OS-daemon mDNS registration."""

import sys
import time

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


def test_local_ip_address_is_dotted_quad() -> None:
    parts: list[str] = discovery.local_ip_address().split(".")
    assert len(parts) == 4
    assert all(0 <= int(part) <= 255 for part in parts)
