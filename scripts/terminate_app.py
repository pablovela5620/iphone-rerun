"""Terminate the running iPhoneRerun app on the target phone (idempotent)."""

import os
import subprocess
import sys

from select_device import resolve_udid


def main() -> None:
    udid: str = os.environ.get("IPHONE_RERUN_DEVICE_UDID") or resolve_udid()
    listing: str = subprocess.run(
        ["xcrun", "devicectl", "device", "info", "processes", "--device", udid],
        capture_output=True, text=True, check=False,
    ).stdout
    pid: str | None = next((line.split()[0] for line in listing.splitlines() if "iPhoneRerun.app/iPhoneRerun" in line), None)
    if pid is None:
        print("terminate_app: app not running")
        return
    res: subprocess.CompletedProcess[str] = subprocess.run(
        ["xcrun", "devicectl", "device", "process", "terminate", "--device", udid, "--pid", pid],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        print(f"terminate_app: failed: {res.stderr.strip()}", file=sys.stderr)
        raise SystemExit(1)
    print(f"terminate_app: terminated pid {pid}")


if __name__ == "__main__":
    main()
