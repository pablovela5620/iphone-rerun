"""Tests for Bonjour service description."""

import socket

from iphone_rerun.discovery import SERVICE_NAME, SERVICE_TYPE, build_service_info, local_ip_address


def test_service_info_describes_ingest_endpoint() -> None:
    info = build_service_info(port=9911, address="192.168.1.77")
    assert info.type == SERVICE_TYPE
    assert info.name == SERVICE_NAME
    assert info.port == 9911
    assert socket.inet_ntoa(info.addresses[0]) == "192.168.1.77"


def test_local_ip_address_is_dotted_quad() -> None:
    address: str = local_ip_address()
    parts: list[str] = address.split(".")
    assert len(parts) == 4
    assert all(0 <= int(part) <= 255 for part in parts)
