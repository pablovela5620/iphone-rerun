"""Tests for Bonjour service registration."""

from iphone_rerun.discovery import SERVICE_NAME, SERVICE_TYPE, local_ip_address, registration_command


def test_registration_command_on_macos(monkeypatch) -> None:
    import sys

    monkeypatch.setattr(sys, "platform", "darwin")
    command: list[str] = registration_command(port=9911)
    assert command == ["dns-sd", "-R", SERVICE_NAME, SERVICE_TYPE, "local", "9911"]


def test_registration_command_on_linux(monkeypatch) -> None:
    import sys

    monkeypatch.setattr(sys, "platform", "linux")
    command: list[str] = registration_command(port=9911)
    assert command == ["avahi-publish", "-s", SERVICE_NAME, SERVICE_TYPE, "9911"]


def test_registration_command_rejects_unsupported_platform(monkeypatch) -> None:
    import sys

    import pytest

    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(RuntimeError, match="no supported mDNS"):
        registration_command(port=9911)


def test_local_ip_address_is_dotted_quad() -> None:
    address: str = local_ip_address()
    parts: list[str] = address.split(".")
    assert len(parts) == 4
    assert all(0 <= int(part) <= 255 for part in parts)


def test_advertiser_respawns_after_unexpected_exit(monkeypatch) -> None:
    """A dying registration child is respawned by the supervisor."""
    import time

    import iphone_rerun.discovery as discovery

    monkeypatch.setattr(discovery, "registration_command", lambda port: ["sleep", "30"])
    monkeypatch.setattr(discovery, "RESPAWN_DELAY_SECONDS", 0.1)
    advertiser = discovery.ServiceAdvertiser(port=59999)
    advertiser.register()
    first = advertiser._process
    assert first is not None
    first.kill()
    deadline: float = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        current = advertiser._process
        if current is not None and current.pid != first.pid and current.poll() is None:
            break
        time.sleep(0.1)
    else:
        advertiser.unregister()
        raise AssertionError("registration child was not respawned")
    advertiser.unregister()
    assert advertiser._process is None
