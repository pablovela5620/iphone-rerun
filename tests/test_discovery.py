"""Tests for Bonjour service registration."""

from iphone_rerun.discovery import SERVICE_NAME, SERVICE_TYPE, local_ip_address, registration_command


def test_registration_command_advertises_ingest_endpoint() -> None:
    command: list[str] = registration_command(port=9911)
    assert command == ["dns-sd", "-R", SERVICE_NAME, SERVICE_TYPE, "local", "9911"]


def test_local_ip_address_is_dotted_quad() -> None:
    address: str = local_ip_address()
    parts: list[str] = address.split(".")
    assert len(parts) == 4
    assert all(0 <= int(part) <= 255 for part in parts)
