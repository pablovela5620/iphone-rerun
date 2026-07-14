"""Supervised OS-daemon mDNS advertisement for the coordinator."""

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from _thread import LockType
from dataclasses import dataclass, field
from typing import Final

SERVICE_TYPE: Final[str] = "_iphone-rerun._tcp"
SERVICE_NAME: Final[str] = "coordinator"
RESPAWN_DELAY_SECONDS: Final[float] = 1.0
NO_ADVERTISE_ENV: Final[str] = "IPHONE_RERUN_NO_ADVERTISE"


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
                "production discovery requires the avahi-utils package (avahi-publish) "
                "and a running avahi-daemon; set IPHONE_RERUN_NO_ADVERTISE=1 only for synthetic CI runs"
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
        command: list[str] = registration_command(self.port)
        sweep_pattern: str = " ".join(command[:-1])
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
