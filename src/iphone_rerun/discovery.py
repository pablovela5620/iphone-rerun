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


class CoordinatorAlreadyAdvertisingError(RuntimeError):
    """Raised when another coordinator owns LAN discovery."""


def enforce_single_coordinator(
    discovered: Sequence[DiscoveredCoordinator],
    *,
    own: DiscoveredCoordinator,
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
        (coordinator for coordinator in discovered if coordinator != own),
        None,
    )
    if other is None:
        return
    message: str = (
        f"another coordinator is already advertising at {other.host}:{other.port}; "
        f"stop it first or set {ALLOW_MULTIPLE_COORDINATORS_ENV}=1"
    )
    if os.environ.get(ALLOW_MULTIPLE_COORDINATORS_ENV) == "1":
        print(f"WARNING: {message}", flush=True)
        return
    raise CoordinatorAlreadyAdvertisingError(message)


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
        )
        if coordinator not in discovered:
            discovered.append(coordinator)
    return discovered


def _parse_dns_sd_browse(output: str) -> list[DiscoveredCoordinator]:
    """Parse SRV records from ``dns-sd -Z`` zone output."""
    discovered: list[DiscoveredCoordinator] = []
    service_suffix: str = f".{SERVICE_TYPE}"
    for line in output.splitlines():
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
        )
        if coordinator not in discovered:
            discovered.append(coordinator)
    return discovered


def browse_coordinators() -> list[DiscoveredCoordinator]:
    """Browse and resolve coordinator advertisements for a bounded window.

    Returns:
        Unique coordinator identities resolved by the host mDNS daemon.

    Raises:
        RuntimeError: If the platform browse facility is unavailable or fails.
    """
    if sys.platform == "darwin":
        command: list[str] = ["dns-sd", "-Z", SERVICE_TYPE, "local"]
        parser: Callable[[str], list[DiscoveredCoordinator]] = _parse_dns_sd_browse
    elif sys.platform.startswith("linux"):
        if shutil.which("avahi-browse") is None:
            raise RuntimeError(
                "avahi-browse not found; run the coordinator through pixi "
                "(the Linux env ships it) or install avahi-utils"
            )
        command = ["avahi-browse", "-rp", SERVICE_TYPE]
        parser = _parse_avahi_browse
    else:
        raise RuntimeError(f"no supported mDNS browse tool for platform {sys.platform!r}")
    output: str
    try:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=BROWSE_SECONDS,
            check=False,
            env=_mdns_environment(),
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
    return parser(output)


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
    """Environment for mDNS tool children.

    conda-forge's avahi clients default to a D-Bus socket under their own
    prefix; point them at the host system bus unless the caller already
    chose one.
    """
    environment: dict[str, str] = dict(os.environ)
    if sys.platform.startswith("linux"):
        environment.setdefault(
            "DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/run/dbus/system_bus_socket"
        )
    return environment


def registration_command(port: int) -> list[str]:
    """Build the platform mDNS registration command.

    Args:
        port: Coordinator gRPC port.

    Returns:
        Long-running OS-daemon registration invocation.

    Raises:
        RuntimeError: If the platform or production discovery tool is unavailable.
    """
    if sys.platform == "darwin":
        return ["dns-sd", "-R", SERVICE_NAME, SERVICE_TYPE, "local", str(port)]
    if sys.platform.startswith("linux"):
        if shutil.which("avahi-publish") is None:
            raise RuntimeError(
                "avahi-publish not found; run the coordinator through pixi "
                "(the Linux env ships it) or install avahi-utils. A running "
                "avahi-daemon is required either way; set "
                "IPHONE_RERUN_NO_ADVERTISE=1 only for synthetic CI runs"
            )
        return ["avahi-publish", "-s", SERVICE_NAME, SERVICE_TYPE, str(port)]
    raise RuntimeError(f"no supported mDNS registration tool for platform {sys.platform!r}")


@dataclass(slots=True)
class ServiceAdvertiser:
    """Register and supervise the coordinator through the host mDNS daemon."""

    port: int
    """Coordinator gRPC port."""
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
        discovered: list[DiscoveredCoordinator] = browse_coordinators()
        enforce_single_coordinator(
            discovered,
            own=DiscoveredCoordinator(
                service_name=SERVICE_NAME,
                host=local_mdns_host(),
                port=self.port,
            ),
        )
        command: list[str] = registration_command(self.port)
        sweep_pattern: str = " ".join(command)
        subprocess.run(["pkill", "-f", sweep_pattern], check=False, capture_output=True)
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
            registration_command(self.port),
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
