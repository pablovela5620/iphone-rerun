"""Print the UDID of the pinned or first available paired iPhone."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def resolve_udid() -> str:
    if override := os.environ.get("IPHONE_RERUN_DEVICE_UDID"):
        return override
    with tempfile.TemporaryDirectory() as tmp:
        report: Path = Path(tmp) / "devices.json"
        res: subprocess.CompletedProcess[str] = subprocess.run(
            ["xcrun", "devicectl", "list", "devices", "--json-output", str(report)],
            capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"devicectl list devices failed: {res.stderr.strip()}")
        devices: list[dict] = json.loads(report.read_text()).get("result", {}).get("devices", [])
    candidates: list[tuple[str, str]] = sorted(
        (d.get("deviceProperties", {}).get("name", ""), d.get("hardwareProperties", {}).get("udid", ""))
        for d in devices
        if d.get("hardwareProperties", {}).get("deviceType") == "iPhone"
        and d.get("connectionProperties", {}).get("pairingState") == "paired"
        and d.get("connectionProperties", {}).get("tunnelState") != "unavailable"
        and d.get("hardwareProperties", {}).get("udid")
    )
    if not candidates:
        raise RuntimeError("no available paired iPhone found; set IPHONE_RERUN_DEVICE_UDID to pin one")
    return candidates[0][1]


if __name__ == "__main__":
    try:
        print(resolve_udid())
    except RuntimeError as err:
        print(f"select_device: {err}", file=sys.stderr)
        raise SystemExit(1) from err
