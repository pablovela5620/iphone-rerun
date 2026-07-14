"""Terminate the running iPhoneRerun app process on the dev phone.

Exits zero when the app is not running (idempotent), nonzero only when a
found process could not be terminated.
"""

import os
import subprocess
import sys

from select_device import resolve_udid

APP_PROCESS_MARKER: str = "iPhoneRerun.app/iPhoneRerun"


def find_pid(udid: str) -> str | None:
    """Return the app's PID on the device, if running.

    Args:
        udid: Target device identifier.

    Returns:
        PID string, or None when the app is not running.
    """
    listing: str = subprocess.run(
        ["xcrun", "devicectl", "device", "info", "processes", "--device", udid],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    for line in listing.splitlines():
        if APP_PROCESS_MARKER in line:
            return line.split()[0]
    return None


def main() -> None:
    """Terminate the app if it is running."""
    udid: str = os.environ.get("IPHONE_RERUN_DEVICE_UDID") or resolve_udid()
    pid: str | None = find_pid(udid)
    if pid is None:
        print("terminate_app: app not running")
        return
    result: subprocess.CompletedProcess[str] = subprocess.run(
        [
            "xcrun", "devicectl", "device", "process", "terminate",
            "--device", udid, "--pid", pid,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(f"terminate_app: failed: {result.stderr.strip()}", file=sys.stderr)
        raise SystemExit(1)
    print(f"terminate_app: terminated pid {pid}")


if __name__ == "__main__":
    main()
