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
        report: dict[str, object] = json.loads(report_path.read_text())
    devices: list[dict[str, object]] = report.get("result", {}).get("devices", [])  # type: ignore[union-attr]
    candidates: list[tuple[str, str]] = []
    for device in devices:
        properties: dict[str, object] = device.get("deviceProperties", {})  # type: ignore[assignment]
        hardware: dict[str, object] = device.get("hardwareProperties", {})  # type: ignore[assignment]
        connection: dict[str, object] = device.get("connectionProperties", {})  # type: ignore[assignment]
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
