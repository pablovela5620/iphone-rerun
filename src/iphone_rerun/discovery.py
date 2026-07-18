"""Supervised OS-daemon mDNS advertisement for the coordinator."""

import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from _thread import LockType
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final
from uuid import uuid4

SERVICE_TYPE: Final[str] = "_iphone-rerun._tcp"
SERVICE_NAME: Final[str] = "coordinator"
RESPAWN_DELAY_SECONDS: Final[float] = 1.0
BROWSE_SECONDS: Final[float] = 2.0
NO_ADVERTISE_ENV: Final[str] = "IPHONE_RERUN_NO_ADVERTISE"
ALLOW_MULTIPLE_COORDINATORS_ENV: Final[str] = "IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS"
_DNS_SD_SRV_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?P<owner>\S+)\s+(?:\d+\s+)?(?:IN\s+)?SRV\s+\d+\s+\d+\s+"
    r"(?P<port>\d+)\s+(?P<host>\S+)"
)


@dataclass(frozen=True, slots=True)
class DiscoveredCoordinator:
    """Resolved identity of one coordinator advertisement."""

    service_name: str
    """mDNS service instance name."""
    host: str
    """Resolved mDNS host name or address."""
    port: int
    """Resolved coordinator TCP port."""
    owner_id: str = ""
    """Unique process owner token advertised in DNS-SD TXT metadata."""


class CoordinatorAlreadyAdvertisingError(RuntimeError):
    """Raised when another coordinator owns LAN discovery."""


@dataclass(frozen=True, slots=True)
class MultipleCoordinatorsPolicy:
    """Process policy for intentionally allowing competing coordinators."""

    allowed: bool
    """Whether the environment explicitly permits multiple coordinators."""


def current_multiple_coordinators_policy() -> MultipleCoordinatorsPolicy:
    """Resolve the coordinator multiplicity override from the environment."""
    return MultipleCoordinatorsPolicy(
        allowed=os.environ.get(ALLOW_MULTIPLE_COORDINATORS_ENV) == "1"
    )


def enforce_single_coordinator(
    discovered: Sequence[DiscoveredCoordinator],
    *,
    own: DiscoveredCoordinator,
    policy: MultipleCoordinatorsPolicy | None = None,
) -> None:
    """Refuse another coordinator advertisement unless explicitly allowed.

    Args:
        discovered: Coordinator advertisements resolved during the browse window.
        own: This coordinator's service identity, used to ignore an exact self-match.

    Raises:
        CoordinatorAlreadyAdvertisingError: If another coordinator exists and the
            override is not enabled.
    """
    other: DiscoveredCoordinator | None = next(
        (
            coordinator
            for coordinator in discovered
            if not (
                own.owner_id
                and coordinator.owner_id
                and coordinator.owner_id == own.owner_id
            )
            and not (not own.owner_id and coordinator == own)
        ),
        None,
    )
    if other is None:
        return
    message: str = (
        f"another coordinator is already advertising at {other.host}:{other.port}; "
        f"stop it first or set {ALLOW_MULTIPLE_COORDINATORS_ENV}=1"
    )
    resolved_policy: MultipleCoordinatorsPolicy = (
        current_multiple_coordinators_policy() if policy is None else policy
    )
    # Before advertising, the override warns about the observed conflict and
    # deliberately continues into registration.
    if resolved_policy.allowed:
        print(f"WARNING: {message}", flush=True)
        return
    raise CoordinatorAlreadyAdvertisingError(message)


def elect_single_coordinator(
    converged: Sequence[DiscoveredCoordinator],
    own_owner_id: str,
) -> DiscoveredCoordinator | None:
    """Return the elected competitor when this owner loses convergence.

    Args:
        converged: Advertisements observed after this process starts advertising.
        own_owner_id: Unique owner token for this process.

    Returns:
        The competitor to report when this process loses, otherwise ``None``.
    """
    contenders: list[DiscoveredCoordinator] = [
        coordinator
        for coordinator in converged
        if coordinator.owner_id != own_owner_id
    ]
    if not contenders:
        return None
    owners: list[str] = [own_owner_id] + [
        coordinator.owner_id or f"legacy:{coordinator.host}:{coordinator.port}"
        for coordinator in contenders
    ]
    if min(owners) == own_owner_id:
        return None
    return min(contenders, key=lambda value: value.owner_id or "")


def _captured_text(captured: bytes | str | None) -> str:
    """Normalize subprocess output captured before a browse timeout."""
    if captured is None:
        return ""
    if isinstance(captured, bytes):
        return captured.decode("utf-8", errors="replace")
    return captured


def _decode_dns_sd_label(value: str) -> str:
    """Decode decimal escapes emitted by dns-sd and Avahi."""
    return re.sub(
        r"\\(\d{3})",
        lambda match: chr(int(match.group(1))),
        value,
    )


def _parse_avahi_browse(output: str) -> list[DiscoveredCoordinator]:
    """Parse resolved records from ``avahi-browse --parsable`` output."""
    discovered: list[DiscoveredCoordinator] = []
    for line in output.splitlines():
        fields: list[str] = line.split(";")
        if len(fields) < 9 or fields[0] != "=":
            continue
        service_name: str = _decode_dns_sd_label(fields[3])
        host: str = _decode_dns_sd_label(fields[6]).rstrip(".")
        try:
            port: int = int(fields[8])
        except ValueError:
            continue
        coordinator: DiscoveredCoordinator = DiscoveredCoordinator(
            service_name=service_name,
            host=host,
            port=port,
            owner_id=_owner_from_txt(fields[9:]),
        )
        if coordinator not in discovered:
            discovered.append(coordinator)
    return discovered


def _parse_dns_sd_browse(output: str) -> list[DiscoveredCoordinator]:
    """Parse SRV records from ``dns-sd -Z`` zone output."""
    discovered: list[DiscoveredCoordinator] = []
    service_suffix: str = f".{SERVICE_TYPE}"
    lines: list[str] = output.splitlines()
    owner_by_service: dict[str, str] = {}
    for line in lines:
        if " TXT " not in line:
            continue
        service_owner, _, txt = line.strip().partition(" TXT ")
        owner_by_service[service_owner.removesuffix(".local.").rstrip(".")] = _owner_from_txt([txt])
    for line in lines:
        match: re.Match[str] | None = _DNS_SD_SRV_PATTERN.match(line.strip())
        if match is None:
            continue
        owner: str = match.group("owner").removesuffix(".local.").rstrip(".")
        if not owner.endswith(service_suffix):
            continue
        service_name: str = _decode_dns_sd_label(owner[: -len(service_suffix)])
        coordinator: DiscoveredCoordinator = DiscoveredCoordinator(
            service_name=service_name,
            host=_decode_dns_sd_label(match.group("host")).rstrip("."),
            port=int(match.group("port")),
            owner_id=owner_by_service.get(owner, ""),
        )
        if coordinator not in discovered:
            discovered.append(coordinator)
    return discovered


def _darwin_registration_command(port: int, owner_id: str) -> list[str]:
    """Build one macOS DNS-SD registration command."""
    command: list[str] = [
        "dns-sd", "-R", SERVICE_NAME, SERVICE_TYPE, "local", str(port)
    ]
    return command + ([f"owner={owner_id}"] if owner_id else [])


def _linux_registration_command(port: int, owner_id: str) -> list[str]:
    """Build one Linux Avahi registration command."""
    command: list[str] = [
        "avahi-publish", "-s", SERVICE_NAME, SERVICE_TYPE, str(port)
    ]
    return command + ([f"owner={owner_id}"] if owner_id else [])


def _default_mdns_environment() -> dict[str, str]:
    """Copy the parent environment for an mDNS child."""
    return dict(os.environ)


def _linux_mdns_environment() -> dict[str, str]:
    """Point conda-forge Avahi clients at the host system D-Bus by default."""
    environment: dict[str, str] = _default_mdns_environment()
    environment.setdefault(
        "DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/run/dbus/system_bus_socket"
    )
    return environment


@dataclass(frozen=True, slots=True)
class MdnsBackend:
    """Complete platform-specific mDNS command and parsing surface."""

    browse_command: tuple[str, ...]
    """Bounded browse invocation passed unchanged to the OS tool."""
    parse: Callable[[str], list[DiscoveredCoordinator]]
    """Parser for combined browse stdout and stderr."""
    registration_command: Callable[[int, str], list[str]]
    """Builder for the supervised registration invocation."""
    environment: Callable[[], dict[str, str]]
    """Builder for the child-process environment."""


_DARWIN_BACKEND: Final[MdnsBackend] = MdnsBackend(
    browse_command=("dns-sd", "-Z", SERVICE_TYPE, "local"),
    parse=_parse_dns_sd_browse,
    registration_command=_darwin_registration_command,
    environment=_default_mdns_environment,
)
_LINUX_BACKEND: Final[MdnsBackend] = MdnsBackend(
    browse_command=("avahi-browse", "-rp", SERVICE_TYPE),
    parse=_parse_avahi_browse,
    registration_command=_linux_registration_command,
    environment=_linux_mdns_environment,
)


def current_backend() -> MdnsBackend:
    """Resolve the complete mDNS backend in the sole platform switch."""
    if sys.platform == "darwin":
        return _DARWIN_BACKEND
    if sys.platform.startswith("linux"):
        if (
            shutil.which("avahi-browse") is None
            or shutil.which("avahi-publish") is None
        ):
            raise RuntimeError(
                "avahi-browse or avahi-publish not found; run the coordinator "
                "through pixi (the Linux env ships them) or install avahi-utils. "
                "A running avahi-daemon is required either way; set "
                "IPHONE_RERUN_NO_ADVERTISE=1 only for synthetic CI runs"
            )
        return _LINUX_BACKEND
    raise RuntimeError(f"no supported mDNS backend for platform {sys.platform!r}")


def browse_coordinators() -> list[DiscoveredCoordinator]:
    """Browse and resolve coordinator advertisements for a bounded window.

    Returns:
        Unique coordinator identities resolved by the host mDNS daemon.

    Raises:
        RuntimeError: If the platform browse facility is unavailable or fails.
    """
    backend: MdnsBackend = current_backend()
    output: str
    try:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            list(backend.browse_command),
            capture_output=True,
            text=True,
            timeout=BROWSE_SECONDS,
            check=False,
            env=backend.environment(),
        )
    except subprocess.TimeoutExpired as error:
        output = _captured_text(error.stdout) + _captured_text(error.stderr)
    except OSError as error:
        raise RuntimeError(f"mDNS coordinator browse failed: {error}") from error
    else:
        output = result.stdout + result.stderr
        if result.returncode != 0:
            detail: str = output.strip() or f"exit code {result.returncode}"
            raise RuntimeError(f"mDNS coordinator browse failed: {detail}")
    return backend.parse(output)


def local_mdns_host() -> str:
    """Return this host's conventional local mDNS name."""
    host: str = socket.gethostname().rstrip(".")
    return host if "." in host else f"{host}.local"


def local_ip_address() -> str:
    """Determine the primary LAN IPv4 address of this host.

    Returns:
        Dotted-quad IPv4 address used for outbound LAN traffic.
    """
    probe_socket: socket.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe_socket.connect(("192.168.255.255", 1))
        address: str = probe_socket.getsockname()[0]
    except OSError:
        address = "127.0.0.1"
    finally:
        probe_socket.close()
    return address


def _mdns_environment() -> dict[str, str]:
    """Return the current platform backend's child-process environment."""
    return current_backend().environment()


def _owner_from_txt(fields: Sequence[str]) -> str:
    """Extract an owner token from platform-specific TXT rendering."""
    for field in fields:
        match: re.Match[str] | None = re.search(r"owner=([0-9a-fA-F-]+)", field)
        if match is not None:
            return match.group(1)
    return ""


def registration_command(port: int, owner_id: str = "") -> list[str]:
    """Build the platform mDNS registration command.

    Args:
        port: Coordinator gRPC port.

    Returns:
        Long-running OS-daemon registration invocation.

    Raises:
        RuntimeError: If the platform or production discovery tool is unavailable.
    """
    backend: MdnsBackend = current_backend()
    return backend.registration_command(port, owner_id)


@dataclass(slots=True)
class ServiceAdvertiser:
    """Register and supervise the coordinator through the host mDNS daemon."""

    port: int
    """Coordinator gRPC port."""
    owner_id: str = field(default_factory=lambda: uuid4().hex)
    """Unique process token used to distinguish our advertisement."""
    _process: subprocess.Popen[bytes] | None = field(default=None)
    """Active registration subprocess."""
    _stopped: bool = field(default=False)
    """Whether unregister requested an intentional stop."""
    _monitor: threading.Thread | None = field(default=None)
    """Supervisor thread for unexpected child exits."""
    _disabled: bool = field(default=False)
    """Whether explicit synthetic/CI mode disabled registration."""
    _lock: LockType = field(default_factory=threading.Lock, init=False, repr=False)
    """Guards stop, process, monitor, and disabled lifecycle state."""

    def register(self) -> str:
        """Start and supervise mDNS registration.

        Returns:
            Host LAN address used in operator output.

        Raises:
            RuntimeError: If registration exits immediately or tooling is absent.
        """
        if os.environ.get(NO_ADVERTISE_ENV) == "1":
            with self._lock:
                self._disabled = True
            print("mDNS advertising DISABLED (synthetic/CI mode)", flush=True)
            return local_ip_address()
        policy: MultipleCoordinatorsPolicy = current_multiple_coordinators_policy()
        discovered: list[DiscoveredCoordinator] = browse_coordinators()
        own = DiscoveredCoordinator(
            service_name=SERVICE_NAME,
            host=local_mdns_host(),
            port=self.port,
            owner_id=self.owner_id,
        )
        enforce_single_coordinator(
            discovered,
            own=own,
            policy=policy,
        )
        with self._lock:
            self._stopped = False
            self._disabled = False
        self._spawn()
        time.sleep(0.2)
        with self._lock:
            process: subprocess.Popen[bytes] | None = self._process
        if process is not None and process.poll() is not None:
            exit_code: int = process.returncode
            with self._lock:
                if self._process is process:
                    self._process = None
            raise RuntimeError(f"mDNS registration exited immediately with code {exit_code}")
        # mDNS is not mutual exclusion. This post-advertise convergence pass
        # is only a best-effort double-check; strict exclusion needs a lease.
        converged: list[DiscoveredCoordinator] = browse_coordinators()
        # After advertising, the override deliberately skips the convergence
        # election instead of warning a second time.
        elected_other: DiscoveredCoordinator | None = (
            None
            if policy.allowed
            else elect_single_coordinator(converged, self.owner_id)
        )
        if elected_other is not None:
            self.unregister()
            raise CoordinatorAlreadyAdvertisingError(
                "mDNS convergence elected another coordinator at "
                f"{elected_other.host}:{elected_other.port}"
            )
        monitor: threading.Thread = threading.Thread(
            target=self._monitor_forever,
            name="iphone-rerun-mdns",
            daemon=True,
        )
        with self._lock:
            self._monitor = monitor
        monitor.start()
        return local_ip_address()

    def _spawn(self) -> None:
        """Launch the platform registration child."""
        process: subprocess.Popen[bytes] = subprocess.Popen(
            registration_command(self.port, self.owner_id),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_mdns_environment(),
        )
        with self._lock:
            stopped: bool = self._stopped
            if not stopped:
                self._process = process
        if stopped:
            process.terminate()
            process.wait(timeout=5.0)

    def _monitor_forever(self) -> None:
        """Respawn registration after unexpected child exits."""
        while True:
            with self._lock:
                process: subprocess.Popen[bytes] | None = self._process
                stopped: bool = self._stopped
            if process is None or stopped:
                return
            exit_code: int = process.wait()
            with self._lock:
                stopped = self._stopped
            if stopped:
                return
            print(f"mDNS registration exited with code {exit_code}; re-registering", flush=True)
            time.sleep(RESPAWN_DELAY_SECONDS)
            with self._lock:
                stopped = self._stopped
            if stopped:
                return
            try:
                self._spawn()
            except OSError as error:
                print(f"mDNS re-registration failed: {error}", flush=True)

    def unregister(self) -> None:
        """Stop advertising and release the registration process."""
        with self._lock:
            self._stopped = True
            process: subprocess.Popen[bytes] | None = self._process
            self._process = None
            monitor: threading.Thread | None = self._monitor
        if process is not None:
            process.terminate()
            process.wait(timeout=5.0)
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join()
