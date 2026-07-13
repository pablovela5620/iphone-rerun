"""Bonjour advertisement so the iPhone can discover the coordinator.

Registration goes through macOS's own mDNSResponder via a supervised
`dns-sd -R` subprocess rather than a Python mDNS responder: python-zeroconf
stopped answering SRV/A queries once its announcement TTLs expired, wedging
phone reconnects, while mDNSResponder serves records for as long as the
registration process lives.
"""

import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Final

SERVICE_TYPE: Final[str] = "_iphone-rerun._tcp"
SERVICE_NAME: Final[str] = "coordinator"

RESPAWN_DELAY_SECONDS: Final[float] = 1.0
"""Pause before re-registering after an unexpected dns-sd exit."""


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
    """Registers the coordinator's ingest endpoint over Bonjour.

    The dns-sd child is supervised for the advertiser's whole lifetime: an
    unexpected exit (mDNSResponder restart, external kill) is logged and the
    registration is respawned, so the advertisement cannot silently vanish.
    """

    port: int
    """TCP port the ingest server listens on."""
    _process: subprocess.Popen[bytes] | None = field(default=None)
    """Running dns-sd registration, alive while advertised."""
    _stopped: bool = field(default=False)
    """Set by unregister so the monitor does not respawn an intended stop."""
    _monitor: threading.Thread | None = field(default=None)
    """Thread waiting on the child and respawning it after failures."""

    def register(self) -> str:
        """Start advertising the service and supervise the registration.

        Returns:
            The host's LAN IPv4 address, for operator logs.

        Raises:
            RuntimeError: If the registration process dies immediately.
        """
        # A killed coordinator orphans its dns-sd child; without this sweep
        # every restart would add another stale registration.
        subprocess.run(
            ["pkill", "-f", f"dns-sd -R {SERVICE_NAME} {SERVICE_TYPE}"],
            check=False,
            capture_output=True,
        )
        self._stopped = False
        self._spawn()
        # dns-sd exits immediately on bad arguments or a dead mDNSResponder;
        # without this check the advertisement would vanish silently.
        time.sleep(0.2)
        process: subprocess.Popen[bytes] | None = self._process
        if process is not None and process.poll() is not None:
            exit_code: int = process.returncode
            self._process = None
            raise RuntimeError(f"dns-sd registration exited immediately with code {exit_code}")
        self._monitor = threading.Thread(
            target=self._monitor_forever,
            name="iphone-rerun-dnssd",
            daemon=True,
        )
        self._monitor.start()
        return local_ip_address()

    def _spawn(self) -> None:
        """Launch the dns-sd registration child."""
        self._process = subprocess.Popen(
            registration_command(self.port),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _monitor_forever(self) -> None:
        """Wait on the child and respawn it after unexpected exits."""
        while True:
            process: subprocess.Popen[bytes] | None = self._process
            if process is None or self._stopped:
                return
            exit_code: int = process.wait()
            if self._stopped:
                return
            print(
                f"dns-sd registration exited with code {exit_code}; re-registering",
                flush=True,
            )
            time.sleep(RESPAWN_DELAY_SECONDS)
            if self._stopped:
                return
            self._spawn()

    def unregister(self) -> None:
        """Stop advertising and release the registration."""
        self._stopped = True
        if self._process is not None:
            self._process.terminate()
            self._process.wait(timeout=5.0)
            self._process = None
