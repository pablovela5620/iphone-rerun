"""Unattended recovery soak for coordinator restarts and app relaunches."""

import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeAlias

import tyro
from serde import SerdeError
from serde.json import from_json

from iphone_rerun.app import STATUS_FILE, STATUS_SCHEMA_VERSION
from iphone_rerun.status import CoordinatorStatus, NodeStatus
from select_device import resolve_udid

APP_BUNDLE: str = os.environ.get("APP_BUNDLE", "com.emve.iPhoneRerun")
RECOVERY_TIMEOUT_SECONDS: float = 120.0
CycleKind: TypeAlias = Literal["coordinator-restart", "app-relaunch"]


def read_status() -> CoordinatorStatus | None:
    """Read a complete current status snapshot, tolerating torn writes."""
    try:
        status: CoordinatorStatus = from_json(
            CoordinatorStatus,
            STATUS_FILE.read_text(),
        )
    except (OSError, ValueError, SerdeError):
        return None
    if status.schema_version != STATUS_SCHEMA_VERSION:
        return None
    return status


def live_node_ids(status: CoordinatorStatus) -> tuple[str, ...]:
    """Return stable identifiers for nodes that are not disconnected."""
    return tuple(
        node_id
        for node_id, node in sorted(status.nodes.items())
        if node.state != "disconnected"
    )


def streaming_node_ids(status: CoordinatorStatus) -> tuple[str, ...]:
    """Return stable identifiers for nodes currently streaming."""
    return tuple(
        node_id
        for node_id, node in sorted(status.nodes.items())
        if node.state == "streaming"
    )


def select_targets(status: CoordinatorStatus) -> tuple[str, ...]:
    """Select every currently live node as an independent recovery target."""
    return live_node_ids(status)


@dataclass(slots=True)
class NodeRecoveryTracker:
    """Own per-node baselines, deadlines, and recovery predicates."""

    minimum_new_samples: int
    """Required sample advancement after the current baseline."""
    deadlines_by_node: dict[str, float] = field(default_factory=dict)
    """Recovery deadline keyed by selected node identifier."""
    baselines_by_node: dict[str, int] = field(default_factory=dict)
    """Current-session sample baseline keyed by node identifier."""
    baseline_session: str | None = None
    """Coordinator session owning the current sample baselines."""

    def select(self, node_ids: tuple[str, ...], now: float) -> None:
        """Install targets and give each one an independent recovery deadline."""
        self.deadlines_by_node = {
            node_id: now + RECOVERY_TIMEOUT_SECONDS for node_id in node_ids
        }

    def rebaseline(self, session_id: str) -> None:
        """Discard dying-coordinator counts when the session changes."""
        if session_id != self.baseline_session:
            self.baselines_by_node.clear()
            self.baseline_session = session_id

    def update(self, node_id: str, node: NodeStatus | None) -> bool:
        """Update one node baseline and return whether it has recovered."""
        if node is None or node.state == "disconnected":
            return False
        baseline: int | None = self.baselines_by_node.get(node_id)
        if baseline is None or node.sample_count < baseline:
            baseline = node.sample_count
            self.baselines_by_node[node_id] = baseline
        age: float = (
            99.0 if node.last_frame_age_seconds is None else node.last_frame_age_seconds
        )
        return (
            node.state == "streaming"
            and node.sample_count - baseline >= self.minimum_new_samples
            and age < 2.0
        )

    def timed_out(self, now: float) -> tuple[str, ...]:
        """Return selected nodes whose independent deadline has elapsed."""
        return tuple(
            node_id
            for node_id, deadline in self.deadlines_by_node.items()
            if now >= deadline
        )


def wait_for_streaming(
    minimum_new_samples: int = 60,
    *,
    required_node_ids: tuple[str, ...] | None = None,
) -> CoordinatorStatus:
    """Wait until every selected live node independently resumes streaming."""
    started: float = time.monotonic()
    tracker: NodeRecoveryTracker = NodeRecoveryTracker(minimum_new_samples)
    tracker.select(required_node_ids or (), started)
    target_node_ids: tuple[str, ...] | None = required_node_ids
    selection_deadline: float = started + RECOVERY_TIMEOUT_SECONDS
    while True:
        now: float = time.monotonic()
        if target_node_ids is None and now >= selection_deadline:
            raise TimeoutError("no live node became available within timeout")
        timed_out_nodes: tuple[str, ...] = tracker.timed_out(now)
        if timed_out_nodes:
            raise TimeoutError(
                "stream did not recover within timeout for: "
                + ", ".join(sorted(timed_out_nodes))
            )
        status: CoordinatorStatus | None = read_status()
        if (
            status is not None
            and status.state == "capturing"
            and status.nodes
            and time.time() - status.written_at < 5.0
        ):
            if target_node_ids is None:
                selected_node_ids: tuple[str, ...] = select_targets(status)
                if selected_node_ids:
                    target_node_ids = selected_node_ids
                    tracker.select(target_node_ids, now)
            # Re-baseline on a new coordinator session or a count reset:
            # right after a restart the dying coordinator's final writes are
            # still fresh, and anchoring growth to its high sample count
            # would demand the new session re-climb it entirely.
            tracker.rebaseline(status.session_id)
            recovered: list[bool] = [
                tracker.update(node_id, status.nodes.get(node_id))
                for node_id in target_node_ids
            ] if target_node_ids else []
            if target_node_ids and all(recovered):
                return status
        time.sleep(1.0)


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


def validate_recovery(
    kind: CycleKind,
    before: CoordinatorStatus,
    after: CoordinatorStatus,
) -> None:
    """Assert that a recovery cycle advanced its expected identity.

    Args:
        kind: Recovery action that was performed.
        before: Last streaming status before the action.
        after: Recovered streaming status after the action.
    """
    if kind == "app-relaunch":
        common_node_ids: set[str] = set(streaming_node_ids(before)) & set(
            streaming_node_ids(after)
        )
        if not common_node_ids or not any(
            after.nodes[node_id].stream_epoch != before.nodes[node_id].stream_epoch
            for node_id in common_node_ids
        ):
            raise AssertionError("app-relaunch epoch did not change")
    if kind == "coordinator-restart" and after.session_id == before.session_id:
        raise AssertionError("coordinator-restart session id did not change")


def main(cycles: int = 6) -> None:
    """Run alternating coordinator-restart and app-relaunch cycles."""
    udid: str = resolve_udid()
    print(f"soak: {cycles} cycles on {udid}, waiting for initial stream")
    status: CoordinatorStatus = wait_for_streaming()
    initial_node_id: str = streaming_node_ids(status)[0]
    initial_node: NodeStatus = status.nodes[initial_node_id]
    print(f"soak: baseline streaming, node={initial_node_id}, epoch={initial_node.stream_epoch}")
    for cycle in range(1, cycles + 1):
        kind: CycleKind = "coordinator-restart" if cycle % 2 == 1 else "app-relaunch"
        before: CoordinatorStatus = status
        started: float = time.monotonic()
        print(f"soak: cycle {cycle}/{cycles} [{kind}]", flush=True)
        if kind == "coordinator-restart":
            restart_coordinator()
        else:
            relaunch_phone_app(udid)
        required_node_ids: tuple[str, ...] = streaming_node_ids(before)
        status = wait_for_streaming(required_node_ids=required_node_ids)
        validate_recovery(kind, before, status)
        recovered_node_id: str = streaming_node_ids(status)[0]
        recovered_node: NodeStatus = status.nodes[recovered_node_id]
        print(
            f"soak: recovered in {time.monotonic() - started:.1f}s "
            f"(session={status.session_id} epoch={recovered_node.stream_epoch} "
            f"samples={recovered_node.sample_count})",
            flush=True,
        )
    print("soak: PASS")


if __name__ == "__main__":
    tyro.cli(main)
