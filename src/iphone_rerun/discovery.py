"""Bonjour advertisement so the iPhone can discover the coordinator."""

import socket
from dataclasses import dataclass, field
from typing import Final

from zeroconf import ServiceInfo, Zeroconf

SERVICE_TYPE: Final[str] = "_iphone-rerun._tcp.local."
SERVICE_NAME: Final[str] = f"coordinator.{SERVICE_TYPE}"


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


def build_service_info(port: int, address: str) -> ServiceInfo:
    """Describe the ingest service for mDNS registration.

    Args:
        port: TCP port the ingest server listens on.
        address: IPv4 address to advertise.

    Returns:
        Zeroconf service descriptor for the coordinator.
    """
    return ServiceInfo(
        type_=SERVICE_TYPE,
        name=SERVICE_NAME,
        addresses=[socket.inet_aton(address)],
        port=port,
        properties={"protocol": "1"},
    )


@dataclass(slots=True)
class ServiceAdvertiser:
    """Registers the coordinator's ingest endpoint over Bonjour."""

    port: int
    """TCP port the ingest server listens on."""
    zeroconf: Zeroconf | None = field(default=None)
    """Active zeroconf instance while registered."""

    def register(self) -> str:
        """Start advertising the service.

        Returns:
            The advertised IPv4 address.
        """
        address: str = local_ip_address()
        self.zeroconf = Zeroconf()
        self.zeroconf.register_service(build_service_info(self.port, address))
        return address

    def unregister(self) -> None:
        """Stop advertising and release mDNS resources."""
        if self.zeroconf is not None:
            self.zeroconf.unregister_all_services()
            self.zeroconf.close()
            self.zeroconf = None
