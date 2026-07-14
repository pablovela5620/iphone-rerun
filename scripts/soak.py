"""Unattended recovery soak for coordinator restarts and app relaunches."""

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeAlias

import tyro

from iphone_rerun.app import STATUS_FILE, STATUS_SCHEMA_VERSION
from select_device import resolve_udid

APP_BUNDLE: str = os.environ.get("APP_BUNDLE", "com.emve.iPhoneRerun")
RECOVERY_TIMEOUT_SECONDS: float = 120.0
CycleKind: TypeAlias = Literal["coordinator-restart", "app-relaunch"]


@dataclass(slots=True)
class Status:
    """Relevant fields from a schema-version-two coordinator snapshot."""

    state: str
    """Derived coordinator state."""
    session_id: str
    """Coordinator process session."""
    node_id: str
    """Connected or latest node."""
    stream_epoch: int
    """Latest capture run."""
    sample_count: int
    """Accepted samples in the coordinator session."""
    last_frame_age_seconds: float | None
    """Age of the newest sample."""
    written_at: float
    """Unix time at which the snapshot was written."""


def read_status() -> Status | None:
    """Read a complete current status snapshot, tolerating torn writes."""
    try:
        raw: dict[str, object] = json.loads(STATUS_FILE.read_text())
        if int(raw["schema_version"]) != STATUS_SCHEMA_VERSION:  # type: ignore[arg-type]
            return None
        age_raw: object = raw["last_frame_age_seconds"]
        return Status(
            state=str(raw["state"]),
            session_id=str(raw["session_id"]),
            node_id=str(raw["node_id"]),
            stream_epoch=int(raw["stream_epoch"]),  # type: ignore[arg-type]
            sample_count=int(raw["sample_count"]),  # type: ignore[arg-type]
            last_frame_age_seconds=float(age_raw) if age_raw is not None else None,  # type: ignore[arg-type]
            written_at=float(raw["written_at"]),  # type: ignore[arg-type]
        )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def wait_for_streaming(minimum_new_samples: int = 60) -> Status:
    """Wait for a fresh, advancing schema-two streaming snapshot."""
    deadline: float = time.monotonic() + RECOVERY_TIMEOUT_SECONDS
    baseline: int | None = None
    baseline_session: str | None = None
    while time.monotonic() < deadline:
        status: Status | None = read_status()
        if (
            status is not None
            and status.state == "streaming"
            and time.time() - status.written_at < 5.0
        ):
            # Re-baseline on a new coordinator session or a count reset:
            # right after a restart the dying coordinator's final writes are
            # still fresh, and anchoring growth to its high sample count
            # would demand the new session re-climb it entirely.
            if (
                baseline is None
                or status.session_id != baseline_session
                or status.sample_count < baseline
            ):
                baseline = status.sample_count
                baseline_session = status.session_id
            age: float = status.last_frame_age_seconds or 99.0
            if status.sample_count - baseline >= minimum_new_samples and age < 2.0:
                return status
        time.sleep(1.0)
    raise TimeoutError("stream did not recover within timeout")


def restart_coordinator() -> None:
    """Kill the UI-bound coordinator and restart it through pixi."""
    subprocess.run("lsof -nP -ti :7860 | xargs kill", shell=True, check=False)
    time.sleep(3.0)
    subprocess.Popen(
        "nohup pixi run app > /tmp/coordinator.log 2>&1 &",
        shell=True,
        cwd=Path(__file__).parent.parent,
    )


def relaunch_phone_app(udid: str) -> None:
    """Terminate and relaunch the selected development phone app."""
    processes: str = subprocess.run(
        ["xcrun", "devicectl", "device", "info", "processes", "--device", udid],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    pid: str | None = next(
        (line.split()[0] for line in processes.splitlines() if "iPhoneRerun.app/iPhoneRerun" in line),
        None,
    )
    if pid is not None:
        subprocess.run(
            [
                "xcrun", "devicectl", "device", "process", "terminate",
                "--device", udid, "--pid", pid,
            ],
            check=False,
            capture_output=True,
        )
        time.sleep(2.0)
    subprocess.run(
        [
            "xcrun", "devicectl", "device", "process", "launch",
            "--device", udid, APP_BUNDLE,
        ],
        check=True,
        capture_output=True,
    )


def validate_recovery(kind: CycleKind, before: Status, after: Status) -> None:
    """Assert that a recovery cycle advanced its expected identity.

    Args:
        kind: Recovery action that was performed.
        before: Last streaming status before the action.
        after: Recovered streaming status after the action.
    """
    if kind == "app-relaunch" and after.stream_epoch == before.stream_epoch:
        raise AssertionError("app-relaunch epoch did not change")
    if kind == "coordinator-restart" and after.session_id == before.session_id:
        raise AssertionError("coordinator-restart session id did not change")


def main(cycles: int = 6) -> None:
    """Run alternating coordinator-restart and app-relaunch cycles."""
    udid: str = resolve_udid()
    print(f"soak: {cycles} cycles on {udid}, waiting for initial stream")
    status: Status = wait_for_streaming()
    print(f"soak: baseline streaming, node={status.node_id}, epoch={status.stream_epoch}")
    for cycle in range(1, cycles + 1):
        kind: CycleKind = "coordinator-restart" if cycle % 2 == 1 else "app-relaunch"
        before: Status = status
        started: float = time.monotonic()
        print(f"soak: cycle {cycle}/{cycles} [{kind}]", flush=True)
        if kind == "coordinator-restart":
            restart_coordinator()
        else:
            relaunch_phone_app(udid)
        status = wait_for_streaming()
        validate_recovery(kind, before, status)
        print(
            f"soak: recovered in {time.monotonic() - started:.1f}s "
            f"(session={status.session_id} epoch={status.stream_epoch} samples={status.sample_count})",
            flush=True,
        )
    print("soak: PASS")


if __name__ == "__main__":
    tyro.cli(main)
