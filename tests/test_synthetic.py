"""Tests for the synthetic Annex-B H.264 source."""

import asyncio
from collections.abc import Callable

import pytest

from iphone_rerun.server import CoordinatorServer
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples
from iphone_rerun.synthetic_client import SyntheticNode
from iphone_rerun.v1 import control_pb2


def _contains_sps(data: bytes) -> bool:
    """Return whether Annex-B bytes contain an SPS NAL unit.

    Args:
        data: Encoded Annex-B access unit.

    Returns:
        Whether an SPS start code and NAL header are present.
    """
    start_codes: tuple[bytes, ...] = (b"\x00\x00\x00\x01", b"\x00\x00\x01")
    offset: int
    for offset in range(len(data)):
        start_code: bytes
        for start_code in start_codes:
            header_offset: int = offset + len(start_code)
            if data.startswith(start_code, offset) and header_offset < len(data):
                if data[header_offset] & 0x1F == 7:
                    return True
    return False


def test_generated_video_is_timed_annex_b_with_self_describing_keyframes() -> None:
    """Synthetic output is paced and each keyframe carries an in-band SPS."""
    fps: int = 12
    duration_seconds: float = 1.0
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160,
        height=96,
        fps=fps,
        duration_seconds=duration_seconds,
    )

    assert samples[0].keyframe is True
    keyframes: list[SyntheticSample] = [sample for sample in samples if sample.keyframe]
    assert all(
        sample.data.startswith((b"\x00\x00\x00\x01", b"\x00\x00\x01"))
        for sample in keyframes
    )
    assert all(_contains_sps(sample.data) for sample in keyframes)
    assert all(
        previous.pts_ns < current.pts_ns
        for previous, current in zip(samples, samples[1:], strict=False)
    )
    assert abs(len(samples) - round(fps * duration_seconds)) <= 1


async def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """Poll an integration predicate until it becomes true."""
    deadline: float = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition did not become true")


@pytest.mark.anyio
async def test_synthetic_node_stop_restart_and_idempotent_start() -> None:
    """The real node lifecycle keeps one sender and advances epoch on restart."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=1.0
    )
    server: CoordinatorServer = CoordinatorServer(host="127.0.0.1", port=0)
    await server.start()
    node: SyntheticNode = SyntheticNode(
        port=server.port, fps=20, loop_count=20, samples=samples
    )
    await node.start()
    await wait_until(lambda: server.health.sample_count >= 2)
    first_epoch: int = node.stream_epoch

    await server.start_capture()
    await server.start_capture()
    await wait_until(
        lambda: len(
            [ack for ack in node.ack_history if ack[0] == control_pb2.COMMAND_TYPE_START]
        )
        >= 3
    )
    assert node.max_active_senders == 1
    assert server.health.last_ack_state == control_pb2.NODE_STATE_STREAMING

    await server.stop_capture()
    await wait_until(lambda: server.health.state == "ready")
    stopped_count: int = server.health.sample_count
    await asyncio.sleep(0.1)
    assert server.health.sample_count == stopped_count

    await server.start_capture()
    await wait_until(lambda: node.stream_epoch > first_epoch)
    await wait_until(lambda: server.health.stream_epoch == node.stream_epoch)
    assert node.max_active_senders == 1
    await node.close()
    await wait_until(lambda: server.health.state == "disconnected")
    await server.stop()


@pytest.mark.anyio
async def test_synthetic_node_reconnect_keeps_session_and_uses_new_epoch() -> None:
    """A transport reconnect performs a fresh handshake without rotating session."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=0.1
    )
    server: CoordinatorServer = CoordinatorServer(host="127.0.0.1", port=0)
    await server.start()
    session_id: str = server.session_id
    node: SyntheticNode = SyntheticNode(
        port=server.port, fps=100, reconnect=1, samples=samples
    )
    await node.start()
    await wait_until(lambda: node.stream_epoch >= 2, timeout=10.0)
    assert node.session_id == session_id
    assert server.session_id == session_id
    assert node.max_active_senders == 1
    await node.close()
    await server.stop()


@pytest.mark.anyio
async def test_streaming_node_without_advancing_samples_becomes_stalled() -> None:
    """Coordinator derives stalled after the two-second advancement deadline."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=0.05
    )
    server: CoordinatorServer = CoordinatorServer(host="127.0.0.1", port=0)
    await server.start()
    node: SyntheticNode = SyntheticNode(port=server.port, fps=100, samples=samples)
    await node.start()
    await wait_until(lambda: server.health.sample_count >= 1)
    await asyncio.sleep(2.1)
    assert server.health.state == "stalled"
    await node.close()
    await server.stop()
