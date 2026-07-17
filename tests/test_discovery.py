"""Tests for supervised OS-daemon mDNS registration."""

import subprocess
import sys
import threading
import time
from typing import Any

import pytest

import iphone_rerun.discovery as discovery
from iphone_rerun.discovery import (
    SERVICE_NAME,
    SERVICE_TYPE,
    DiscoveredCoordinator,
    ServiceAdvertiser,
    browse_coordinators,
    elect_single_coordinator,
    enforce_single_coordinator,
)


@pytest.fixture(autouse=True)
def empty_coordinator_browse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests off the real LAN mDNS browser."""
    monkeypatch.setattr(discovery, "browse_coordinators", lambda: [])


def test_single_coordinator_guard_refuses_discovered_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS", raising=False)
    discovered: list[DiscoveredCoordinator] = [
        DiscoveredCoordinator(service_name=SERVICE_NAME, host="studio.local", port=50051)
    ]

    with pytest.raises(RuntimeError, match="studio\\.local:50051"):
        enforce_single_coordinator(
            discovered,
            own=DiscoveredCoordinator(
                service_name=SERVICE_NAME,
                host="laptop.local",
                port=50051,
            ),
        )


def test_single_coordinator_guard_override_warns_and_proceeds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS", "1")
    discovered: list[DiscoveredCoordinator] = [
        DiscoveredCoordinator(service_name=SERVICE_NAME, host="studio.local", port=50052)
    ]

    enforce_single_coordinator(
        discovered,
        own=DiscoveredCoordinator(
            service_name=SERVICE_NAME,
            host="laptop.local",
            port=50051,
        ),
    )

    warning: str = capsys.readouterr().out
    assert "WARNING: another coordinator is already advertising" in warning
    assert "studio.local:50052" in warning


def test_single_coordinator_guard_allows_empty_browse_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS", raising=False)

    enforce_single_coordinator(
        [],
        own=DiscoveredCoordinator(
            service_name=SERVICE_NAME,
            host="laptop.local",
            port=50051,
        ),
    )

    assert capsys.readouterr().out == ""


def test_single_coordinator_guard_ignores_exact_own_identity(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS", raising=False)
    own: DiscoveredCoordinator = DiscoveredCoordinator(
        service_name=SERVICE_NAME,
        host="laptop.local",
        port=50051,
    )

    enforce_single_coordinator([own], own=own)

    assert capsys.readouterr().out == ""


def test_post_advertise_election_returns_only_the_losing_contender() -> None:
    """The stable minimum owner wins a converged simultaneous advertisement."""
    coordinators: list[DiscoveredCoordinator] = [
        DiscoveredCoordinator(SERVICE_NAME, "alpha.local", 50051, owner_id="a"),
        DiscoveredCoordinator(SERVICE_NAME, "bravo.local", 50051, owner_id="b"),
    ]

    assert elect_single_coordinator(coordinators, "a") is None
    assert elect_single_coordinator(coordinators, "b") == coordinators[0]


def test_macos_browse_resolves_host_and_port_from_fake_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output: str = (
        "_iphone-rerun._tcp PTR coordinator._iphone-rerun._tcp\n"
        "coordinator._iphone-rerun._tcp SRV 0 0 50051 studio.local.\n"
    )
    result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
        args=["dns-sd"],
        returncode=0,
        stdout=output,
        stderr="",
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(discovery.subprocess, "run", lambda *_args, **_kwargs: result)

    assert browse_coordinators() == [
        DiscoveredCoordinator(
            service_name=SERVICE_NAME,
            host="studio.local",
            port=50051,
        )
    ]


def test_linux_browse_resolves_host_and_port_from_fake_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output: str = (
        "=;eth0;IPv4;coordinator;_iphone-rerun._tcp;local;"
        "studio.local;192.168.1.4;50052;\"\"\n"
    )
    result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
        args=["avahi-browse"],
        returncode=0,
        stdout=output,
        stderr="",
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(discovery.shutil, "which", lambda _name: "/usr/bin/avahi-browse")
    monkeypatch.setattr(discovery.subprocess, "run", lambda *_args, **_kwargs: result)

    assert browse_coordinators() == [
        DiscoveredCoordinator(
            service_name=SERVICE_NAME,
            host="studio.local",
            port=50052,
        )
    ]


def test_registration_command_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert discovery.registration_command(50051) == [
        "dns-sd", "-R", SERVICE_NAME, SERVICE_TYPE, "local", "50051"
    ]
    assert discovery.registration_command(50051, "abc123")[-1] == "owner=abc123"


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
    monkeypatch.setattr(
        discovery,
        "browse_coordinators",
        lambda: pytest.fail("browsed"),
    )
    monkeypatch.setattr(discovery.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("spawned"))
    ServiceAdvertiser(port=59999).register()
    assert "mDNS advertising DISABLED (synthetic/CI mode)" in capsys.readouterr().out


def test_advertiser_refuses_discovered_other_before_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IPHONE_RERUN_NO_ADVERTISE", raising=False)
    monkeypatch.delenv("IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS", raising=False)
    monkeypatch.setattr(
        discovery,
        "browse_coordinators",
        lambda: [
            DiscoveredCoordinator(
                service_name=SERVICE_NAME,
                host="studio.local",
                port=50051,
            )
        ],
    )
    monkeypatch.setattr(
        discovery.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("registered"),
    )

    with pytest.raises(RuntimeError, match="studio\\.local:50051"):
        ServiceAdvertiser(port=59999).register()


def test_post_advertise_election_withdraws_losing_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simultaneous empty browses converge after both owners advertise."""
    class FakeProcess:
        @classmethod
        def __class_getitem__(cls, _item: object) -> type["FakeProcess"]:
            return cls

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.returncode: int | None = None
            self.terminated: bool = False

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        def wait(self, timeout: float | None = None) -> int:
            assert timeout == 5.0
            return self.returncode or 0

    browses: list[list[DiscoveredCoordinator]] = [
        [],
        [DiscoveredCoordinator(SERVICE_NAME, "studio.local", 50051, owner_id="a")],
    ]
    monkeypatch.delenv("IPHONE_RERUN_NO_ADVERTISE", raising=False)
    monkeypatch.delenv("IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS", raising=False)
    monkeypatch.setattr(discovery, "browse_coordinators", lambda: browses.pop(0))
    monkeypatch.setattr(discovery, "registration_command", lambda _port, _owner="": ["fake-mdns"])
    monkeypatch.setattr(discovery.subprocess, "Popen", FakeProcess)
    advertiser = ServiceAdvertiser(port=59999, owner_id="b")

    with pytest.raises(RuntimeError, match="convergence elected"):
        advertiser.register()

    assert advertiser._process is None


def test_advertiser_respawns_after_unexpected_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IPHONE_RERUN_NO_ADVERTISE", raising=False)
    monkeypatch.setattr(discovery, "registration_command", lambda _port, _owner="": ["sleep", "30"])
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
    monkeypatch.setattr(discovery, "registration_command", lambda _port, _owner="": ["fake-mdns"])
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
