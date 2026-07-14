"""Unattended soak: coordinator restarts and app relaunches must self-heal.

Runs alternating disruption cycles and asserts the stream recovers each time
with a single, advancing sample flow and no stale state. Requires the
coordinator started via `pixi run app` and the app installed on Mini1.
"""

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import tyro

from iphone_rerun.app import STATUS_FILE

MINI1_UDID: str = os.environ["MINI1_UDID"]
"""Dev-phone UDID from the pixi activation env (run via `pixi run`)."""
APP_BUNDLE: str = os.environ["APP_BUNDLE"]
"""App bundle identifier from the pixi activation env."""
RECOVERY_TIMEOUT_SECONDS: float = 120.0
"""Worst observed recovery is ~90s: pixi app spawn (~10s) + client backoff
(cap 8s) + up to two 10s connect-watchdog rounds while mDNS re-resolves."""


@dataclass(slots=True)
class Status:
    """Snapshot parsed from the coordinator's status file."""

    connected: bool
    """Whether a hello-authenticated client is connected."""
    device_id: str | None
    """Connected device identifier."""
    sample_count: int
    """Samples received on the current connection."""
    last_frame_age_seconds: float | None
    """Seconds since the most recent sample."""
    written_at: float
    """Unix time the coordinator wrote this snapshot."""


def read_status() -> Status | None:
    """Read the latest coordinator status snapshot.

    Returns:
        Parsed status, or None when the file is missing or torn.
    """
    try:
        raw: dict[str, object] = json.loads(STATUS_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return Status(
        connected=bool(raw["connected"]),
        device_id=raw["device_id"] if isinstance(raw["device_id"], str) else None,
        sample_count=int(raw["sample_count"]),  # type: ignore[arg-type]
        last_frame_age_seconds=(
            float(raw["last_frame_age_seconds"])  # type: ignore[arg-type]
            if raw["last_frame_age_seconds"] is not None
            else None
        ),
        written_at=float(raw["written_at"]),  # type: ignore[arg-type]
    )


def wait_for_streaming(minimum_new_samples: int = 60) -> Status:
    """Block until the stream is connected and samples advance.

    Args:
        minimum_new_samples: Samples that must accumulate after connection.

    Returns:
        The status snapshot that satisfied the condition.

    Raises:
        TimeoutError: If recovery does not happen in time.
    """
    deadline: float = time.monotonic() + RECOVERY_TIMEOUT_SECONDS
    baseline: int | None = None
    while time.monotonic() < deadline:
        status: Status | None = read_status()
        now: float = time.time()
        if status is not None and status.connected and now - status.written_at < 5.0:
            if baseline is None:
                baseline = status.sample_count
            grown: int = status.sample_count - baseline
            if grown >= minimum_new_samples and (status.last_frame_age_seconds or 99) < 2.0:
                return status
        time.sleep(1.0)
    raise TimeoutError("stream did not recover within timeout")


def restart_coordinator() -> None:
    """Kill the coordinator process and start a fresh one."""
    subprocess.run("lsof -nP -ti :7860 | xargs kill", shell=True, check=False)
    time.sleep(3.0)
    subprocess.Popen(
        "nohup pixi run app > /tmp/coordinator.log 2>&1 &",
        shell=True,
        cwd=Path(__file__).parent.parent,
    )


def relaunch_phone_app() -> None:
    """Terminate the app on Mini1 and launch it again."""
    processes: str = subprocess.run(
        ["xcrun", "devicectl", "device", "info", "processes", "--device", MINI1_UDID],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    pid: str | None = None
    for line in processes.splitlines():
        if "iPhoneRerun.app/iPhoneRerun" in line:
            pid = line.split()[0]
            break
    if pid is not None:
        subprocess.run(
            ["xcrun", "devicectl", "device", "process", "terminate",
             "--device", MINI1_UDID, "--pid", pid],
            check=False,
            capture_output=True,
        )
        time.sleep(2.0)
    subprocess.run(
        ["xcrun", "devicectl", "device", "process", "launch",
         "--device", MINI1_UDID, APP_BUNDLE],
        check=True,
        capture_output=True,
    )


def main(cycles: int = 6) -> None:
    """Run the alternating soak cycles.

    Args:
        cycles: Number of disruption cycles, alternating coordinator
            restarts and app relaunches.
    """
    print(f"soak: {cycles} cycles, waiting for initial stream")
    status: Status = wait_for_streaming()
    print(f"soak: baseline streaming ok, device={status.device_id}")
    for cycle in range(1, cycles + 1):
        kind: str = "coordinator-restart" if cycle % 2 == 1 else "app-relaunch"
        print(f"soak: cycle {cycle}/{cycles} [{kind}]", flush=True)
        started: float = time.monotonic()
        if kind == "coordinator-restart":
            restart_coordinator()
        else:
            relaunch_phone_app()
        status = wait_for_streaming()
        elapsed: float = time.monotonic() - started
        print(
            f"soak: cycle {cycle} recovered in {elapsed:.1f}s "
            f"(device={status.device_id} samples={status.sample_count})",
            flush=True,
        )
    print("soak: PASS — all cycles recovered with a single advancing stream")


if __name__ == "__main__":
    tyro.cli(main)
