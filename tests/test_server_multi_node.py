"""Integration tests for session-scoped multi-node coordination."""

import asyncio
import json
from pathlib import Path
from typing import Any

import grpc
import pytest

from iphone_rerun.server import CoordinatorServer
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples
from iphone_rerun.synthetic_client import SyntheticNode
from iphone_rerun.v1 import control_pb2, service_pb2_grpc


async def _wait_until(predicate: Any, timeout: float = 5.0) -> None:
    """Poll an integration predicate until it becomes true."""
    deadline: float = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition did not become true")


def _samples() -> list[SyntheticSample]:
    """Return a short sequence suitable for coordinator integration."""
    return generate_h264_samples(
        width=160,
        height=96,
        fps=10,
        duration_seconds=0.2,
    )


@pytest.mark.anyio
async def test_two_nodes_share_one_start_and_stop_capture(tmp_path: Path) -> None:
    """Both live nodes receive the same session Start and Stop boundary."""
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1",
        port=0,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    nodes: list[SyntheticNode] = [
        SyntheticNode(
            port=server.port,
            node_id=node_id,
            samples=_samples(),
            loop_count=20,
        )
        for node_id in ("phone-a", "phone-b")
    ]
    try:
        await asyncio.gather(*(node.start() for node in nodes))
        capture_id: str = await server.start_capture()
        await _wait_until(
            lambda: all(
                any(
                    command_type == control_pb2.COMMAND_TYPE_START
                    and command_id == capture_id
                    for command_type, _state, command_id in node.ack_history
                )
                for node in nodes
            )
        )
        await _wait_until(
            lambda: all(
                server.health.nodes[node_id].sample_count > 0
                for node_id in ("phone-a", "phone-b")
            )
        )
        assert set(server.health.nodes) == {"phone-a", "phone-b"}
        assert server.health.state == "capturing"

        await server.stop_capture()
        await _wait_until(
            lambda: all(
                any(command_type == control_pb2.COMMAND_TYPE_STOP for command_type, _state, _id in node.ack_history)
                for node in nodes
            )
        )
        assert server.health.capture.active is False
        assert server.health.state == "idle"
        report_path: Path = (
            tmp_path
            / "transfer"
            / "accepted"
            / nodes[0].recording_id
            / "sync_report.json"
        )
        assert report_path.is_file()
        report = json.loads(report_path.read_text())
        assert report["capture_id"] == capture_id
        assert set(report["nodes"]) == {"phone-a", "phone-b"}
        await nodes[1].close()
        await _wait_until(
            lambda: server.health.nodes["phone-b"].state == "disconnected"
        )
        assert set(server.health.nodes) == {"phone-a", "phone-b"}
    finally:
        await asyncio.gather(*(node.close() for node in nodes))
        await server.stop()


@pytest.mark.anyio
async def test_node_joining_active_capture_is_started_automatically(
    tmp_path: Path,
) -> None:
    """Open admission starts a late hello with the existing capture id."""
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1",
        port=0,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    first: SyntheticNode = SyntheticNode(
        port=server.port,
        node_id="phone-a",
        samples=_samples(),
        loop_count=20,
    )
    second: SyntheticNode = SyntheticNode(
        port=server.port,
        node_id="phone-b",
        samples=_samples(),
        loop_count=20,
    )
    try:
        await first.start()
        capture_id: str = await server.start_capture()
        await second.start()
        await _wait_until(
            lambda: any(
                command_type == control_pb2.COMMAND_TYPE_START
                and command_id == capture_id
                for command_type, _state, command_id in second.ack_history
            )
        )
        assert set(server.health.nodes) == {"phone-a", "phone-b"}
    finally:
        await asyncio.gather(first.close(), second.close())
        await server.stop()


@pytest.mark.anyio
async def test_same_node_reconnect_supersedes_without_displacing_other_node(
    coordinator: CoordinatorServer,
) -> None:
    """Newest wins per node while different node identifiers coexist."""
    channels: list[grpc.aio.Channel] = [
        grpc.aio.insecure_channel(
            f"127.0.0.1:{coordinator.port}",
            options=(("grpc.use_local_subchannel_pool", 1),),
        )
        for _index in range(3)
    ]
    calls: list[Any] = [
        service_pb2_grpc.CoordinatorServiceStub(channel).Control()
        for channel in channels
    ]

    async def hello(call: Any, node_id: str) -> None:
        await call.write(control_pb2.NodeMessage(hello=control_pb2.NodeHello(
            protocol_version=control_pb2.PROTOCOL_VERSION_7,
            node_id=node_id,
        )))
        assert (await call.read()).WhichOneof("msg") == "welcome"

    try:
        await hello(calls[0], "phone-a")
        await hello(calls[1], "phone-b")
        await hello(calls[2], "phone-a")
        old_response: Any = await asyncio.wait_for(calls[0].read(), timeout=1.0)
        while old_response is not grpc.aio.EOF:
            old_response = await asyncio.wait_for(calls[0].read(), timeout=1.0)
        assert coordinator.node_registry.node_ids() == {"phone-a", "phone-b"}
        phone_a = coordinator.node_registry.get("phone-a")
        phone_b = coordinator.node_registry.get("phone-b")
        assert phone_a is not None and phone_b is not None
        assert phone_a.peer != phone_b.peer
    finally:
        for call in calls:
            call.cancel()
        for channel in channels:
            await channel.close()


@pytest.mark.anyio
async def test_time_sync_pongs_publish_health_and_viewer_mapping(
    tmp_path: Path,
) -> None:
    """Synthetic pongs populate schema health and the shared ClockRegistry."""
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1",
        port=0,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    node: SyntheticNode = SyntheticNode(
        port=server.port,
        node_id="phone-sync",
        samples=_samples(),
    )
    try:
        await node.start()
        await _wait_until(
            lambda: server.health.nodes["phone-sync"].sync.synchronized
        )
        sync = server.health.nodes["phone-sync"].sync
        mapping = server.clock_registry.sync("phone-sync")
        assert mapping is not None
        assert mapping.offset_ns == sync.offset_ns
        assert mapping.uncertainty_ns == sync.uncertainty_ns
    finally:
        await node.close()
        await server.stop()
