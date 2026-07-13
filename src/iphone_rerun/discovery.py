"""Bonjour advertisement so the iPhone can discover the coordinator.

Registration goes through macOS's own mDNSResponder via a supervised
`dns-sd -R` subprocess rather than a Python mDNS responder: python-zeroconf
stopped answering SRV/A queries once its announcement TTLs expired, wedging
phone reconnects, while mDNSResponder serves records for as long as the
registration process lives.
"""

import socket
import subprocess
import time
from dataclasses import dataclass, field
from typing import Final

SERVICE_TYPE: Final[str] = "_iphone-rerun._tcp"
SERVICE_NAME: Final[str] = "coordinator"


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


def registration_command(port: int) -> list[str]:
    """Build the mDNSResponder registration command.

    Args:
        port: TCP port the ingest server listens on.

    Returns:
        dns-sd invocation advertising the coordinator service.
    """
    return ["dns-sd", "-R", SERVICE_NAME, SERVICE_TYPE, "local", str(port)]


@dataclass(slots=True)
class ServiceAdvertiser:
    """Registers the coordinator's ingest endpoint over Bonjour."""

    port: int
    """TCP port the ingest server listens on."""
    _process: subprocess.Popen[bytes] | None = field(default=None)
    """Running dns-sd registration, alive while advertised."""

    def register(self) -> str:
        """Start advertising the service.

        Returns:
            The host's LAN IPv4 address, for operator logs.
        """
        # A killed coordinator orphans its dns-sd child; without this sweep
        # every restart would add another stale registration.
        subprocess.run(
            ["pkill", "-f", f"dns-sd -R {SERVICE_NAME} {SERVICE_TYPE}"],
            check=False,
            capture_output=True,
        )
        self._process = subprocess.Popen(
            registration_command(self.port),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # dns-sd exits immediately on bad arguments or a dead mDNSResponder;
        # without this check the advertisement would vanish silently.
        time.sleep(0.2)
        exit_code: int | None = self._process.poll()
        if exit_code is not None:
            self._process = None
            raise RuntimeError(f"dns-sd registration exited immediately with code {exit_code}")
        return local_ip_address()

    def unregister(self) -> None:
        """Stop advertising and release the registration."""
        if self._process is not None:
            self._process.terminate()
            self._process.wait(timeout=5.0)
            self._process = None
