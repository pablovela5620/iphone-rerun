"""Print the UDID of the development iPhone.

Resolution order:

1. ``IPHONE_RERUN_DEVICE_UDID`` environment variable, for deterministic
   automation and CI.
2. The first available paired iPhone reported by ``devicectl``, ordered by
   device name so the choice is stable across runs.

Exits nonzero with a diagnostic on stderr when no device is found.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TypedDict


class DeviceProperties(TypedDict, total=False):
    """Device properties read from a devicectl report."""

    name: str


class HardwareProperties(TypedDict, total=False):
    """Hardware properties read from a devicectl report."""

    udid: str
    deviceType: str


class ConnectionProperties(TypedDict, total=False):
    """Connection properties read from a devicectl report."""

    pairingState: str
    tunnelState: str


class Device(TypedDict, total=False):
    """Relevant slice of one devicectl device record."""

    deviceProperties: DeviceProperties
    hardwareProperties: HardwareProperties
    connectionProperties: ConnectionProperties


class Result(TypedDict, total=False):
    """Relevant slice of the devicectl result object."""

    devices: list[Device]


class DeviceList(TypedDict, total=False):
    """Relevant slice of the devicectl device-list document."""

    result: Result


def discover_udid() -> str:
    """Return the UDID of the first available paired iPhone.

    Returns:
        CoreDevice UDID string.

    Raises:
        RuntimeError: If devicectl fails or no available iPhone is paired.
    """
    with tempfile.TemporaryDirectory() as scratch:
        report_path: Path = Path(scratch) / "devices.json"
        result: subprocess.CompletedProcess[str] = subprocess.run(
            [
                "xcrun",
                "devicectl",
                "list",
                "devices",
                "--json-output",
                str(report_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"devicectl list devices failed: {result.stderr.strip()}")
        report: DeviceList = json.loads(report_path.read_text())
    report_result: Result = report.get("result", {})
    devices: list[Device] = report_result.get("devices", [])
    candidates: list[tuple[str, str]] = []
    for device in devices:
        properties: DeviceProperties = device.get("deviceProperties", {})
        hardware: HardwareProperties = device.get("hardwareProperties", {})
        connection: ConnectionProperties = device.get("connectionProperties", {})
        if hardware.get("deviceType") != "iPhone":
            continue
        if connection.get("pairingState") != "paired":
            continue
        if connection.get("tunnelState") == "unavailable":
            continue
        name: str = properties.get("name", "")
        udid: str = hardware.get("udid", "")
        if udid:
            candidates.append((name, udid))
    if not candidates:
        raise RuntimeError(
            "no available paired iPhone found; set IPHONE_RERUN_DEVICE_UDID to pin one"
        )
    candidates.sort()
    return candidates[0][1]


def resolve_udid() -> str:
    """Return the dev-phone UDID, honoring the environment override.

    Returns:
        UDID from ``IPHONE_RERUN_DEVICE_UDID`` when set, else discovery.

    Raises:
        RuntimeError: If discovery finds no available paired iPhone.
    """
    override: str | None = os.environ.get("IPHONE_RERUN_DEVICE_UDID")
    if override:
        return override
    return discover_udid()


def main() -> None:
    """Print the selected device UDID."""
    try:
        print(resolve_udid())
    except RuntimeError as error:
        print(f"select_device: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
