"""Tests for the synthetic Annex-B H.264 source."""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from iphone_rerun.node_registry import NodeConnection
from iphone_rerun.server import CoordinatorServer
from iphone_rerun.synthetic import (
    SyntheticSample,
    annex_b_nal_types,
    generate_h264_samples,
)
from iphone_rerun.synthetic_client import SyntheticNode
from iphone_rerun.streams import (
    CONFIDENCE_ARKIT,
    DEPTH_ARKIT,
    IMU_MOTION,
    POSE_ARKIT,
    VIDEO_WIDE,
)
from iphone_rerun.v1 import control_pb2, video_pb2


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
    assert all(7 in annex_b_nal_types(sample.data) for sample in keyframes)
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
async def test_synthetic_node_stop_restart_and_idempotent_start(tmp_path: Path) -> None:
    """The real node lifecycle keeps one sender and advances epoch on restart."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=1.0
    )
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, auto_start=True,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    node: SyntheticNode = SyntheticNode(
        port=server.port, fps=20, loop_count=20, samples=samples
    )
    await node.start()
    await wait_until(lambda: server.health.nodes["synthetic-cam"].sample_count >= 2)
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
    assert server.health.nodes["synthetic-cam"].last_ack_state == control_pb2.NODE_STATE_STREAMING

    await server.stop_capture()
    await wait_until(lambda: server.health.nodes["synthetic-cam"].state == "ready")
    stopped_count: int = server.health.nodes["synthetic-cam"].sample_count
    await asyncio.sleep(0.1)
    assert server.health.nodes["synthetic-cam"].sample_count == stopped_count

    await server.start_capture()
    await wait_until(lambda: node.stream_epoch > first_epoch)
    await wait_until(lambda: server.health.nodes["synthetic-cam"].stream_epoch == node.stream_epoch)
    assert node.max_active_senders == 1
    await node.close()
    await wait_until(lambda: server.health.nodes["synthetic-cam"].state == "disconnected")
    await server.stop()


@pytest.mark.anyio
async def test_synthetic_node_deletes_recordings_and_acknowledges_through_control(
    tmp_path: Path,
) -> None:
    """A requested deletion reaches the node and its matching ack updates health."""
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1",
        port=0,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    node: SyntheticNode = SyntheticNode(port=server.port)
    node.recording_id = "sealed-recording"
    try:
        await node.start()
        command_id: str = await server.request_delete_recordings()

        await wait_until(
            lambda: any(
                command_type == control_pb2.COMMAND_TYPE_DELETE_RECORDINGS
                and ack_command_id == command_id
                for command_type, _state, ack_command_id in node.ack_history
            )
        )
        await wait_until(
            lambda: server.health.nodes["synthetic-cam"].last_ack_state
            == control_pb2.NODE_STATE_READY
        )

        connection: NodeConnection | None = server.node_registry.get("synthetic-cam")
        assert connection is not None
        assert command_id not in connection.pending_commands
        assert node.recording_id == ""
    finally:
        await node.close()
        await server.stop()


@pytest.mark.anyio
async def test_synthetic_node_reconnect_keeps_session_and_uses_new_epoch(
    tmp_path: Path,
) -> None:
    """A transport reconnect performs a fresh handshake without rotating session."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=0.1
    )
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, auto_start=True,
        transfer_root=tmp_path / "transfer",
    )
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
async def test_streaming_node_without_advancing_samples_becomes_stalled(
    tmp_path: Path,
) -> None:
    """Coordinator derives stalled after the two-second advancement deadline."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=0.05
    )
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, auto_start=True,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    node: SyntheticNode = SyntheticNode(port=server.port, fps=100, samples=samples)
    await node.start()
    await wait_until(lambda: server.health.nodes["synthetic-cam"].sample_count >= 1)
    await asyncio.sleep(2.1)
    assert server.health.nodes["synthetic-cam"].state == "stalled"
    await node.close()
    await server.stop()


@pytest.mark.anyio
async def test_synthetic_full_multimodal_lifecycle_over_loopback(
    tmp_path: Path,
) -> None:
    """The default synthetic node advances every advertised stream."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=0.2
    )
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, auto_start=True,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    node: SyntheticNode = SyntheticNode(
        port=server.port,
        fps=100,
        imu_rate=200,
        samples=samples,
    )
    await node.start()
    expected_streams: set[str] = {
        VIDEO_WIDE, POSE_ARKIT, IMU_MOTION,
        DEPTH_ARKIT, CONFIDENCE_ARKIT,
    }
    await wait_until(
        lambda: expected_streams.issubset(server.health.nodes["synthetic-cam"].streams)
        and all(server.health.nodes["synthetic-cam"].streams[stream].sample_count > 0 for stream in expected_streams),
        timeout=10.0,
    )
    assert all(server.health.nodes["synthetic-cam"].capabilities[stream].supported for stream in expected_streams)
    assert server.health.nodes["synthetic-cam"].thermal_state == "nominal"
    assert server.health.nodes["synthetic-cam"].battery_level == 1.0
    await node.close()
    await server.stop()


@pytest.mark.anyio
async def test_welcome_auto_enables_supported_depth_streams(tmp_path: Path) -> None:
    """A depth-capable node is asked to enable depth right after welcome."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=0.1
    )
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, auto_start=True,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    node: SyntheticNode = SyntheticNode(port=server.port, fps=100, samples=samples)
    await node.start()
    await wait_until(
        lambda: DEPTH_ARKIT in server.health.nodes["synthetic-cam"].applied_configuration
    )
    applied = server.health.nodes["synthetic-cam"].applied_configuration
    assert applied[DEPTH_ARKIT].enabled is True
    assert applied[CONFIDENCE_ARKIT].enabled is True
    await node.close()
    await server.stop()


@pytest.mark.anyio
async def test_synthetic_capability_subset_never_emits_unadvertised_depth(
    tmp_path: Path,
) -> None:
    """A non-LiDAR synthetic capability subset creates no depth stream."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=0.1
    )
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, auto_start=True,
        transfer_root=tmp_path / "transfer",
    )
    await server.start()
    node: SyntheticNode = SyntheticNode(
        port=server.port,
        fps=100,
        samples=samples,
        loop_count=100,
        streams="video,pose,imu",
    )
    await node.start()
    await wait_until(lambda: server.health.nodes["synthetic-cam"].streams.get(IMU_MOTION) is not None)
    assert server.health.nodes["synthetic-cam"].capabilities[DEPTH_ARKIT].supported is False
    assert DEPTH_ARKIT not in server.health.nodes["synthetic-cam"].streams
    assert CONFIDENCE_ARKIT not in server.health.nodes["synthetic-cam"].streams
    before_imu: int = server.health.nodes["synthetic-cam"].streams[IMU_MOTION].sample_count
    await server.request_configuration({IMU_MOTION: True, DEPTH_ARKIT: True})
    await wait_until(lambda: DEPTH_ARKIT in server.health.nodes["synthetic-cam"].applied_configuration)
    await wait_until(lambda: server.health.nodes["synthetic-cam"].streams[IMU_MOTION].sample_count > before_imu)
    assert server.health.nodes["synthetic-cam"].applied_configuration[DEPTH_ARKIT].enabled is False
    assert server.health.nodes["synthetic-cam"].applied_configuration[DEPTH_ARKIT].detail
    await node.close()
    await server.stop()


@pytest.mark.anyio
async def test_synthetic_imu_advances_while_video_rpc_is_backpressured(
    tmp_path: Path,
) -> None:
    """The independent IMU sender does not wait for video RPC completion."""

    class BackpressuredVideoServer(CoordinatorServer):
        """Coordinator that deliberately withholds the video stream response."""

        def __init__(self) -> None:
            super().__init__(
                host="127.0.0.1",
                port=0,
                auto_start=True,
                transfer_root=tmp_path / "transfer",
            )
            self.video_started: asyncio.Event = asyncio.Event()
            self.release_video: asyncio.Event = asyncio.Event()

        async def StreamVideo(
            self,
            request_iterator: AsyncIterator[video_pb2.VideoSample],
            context: Any,
        ) -> video_pb2.VideoStreamSummary:
            """Hold video before consumption while other RPCs remain runnable."""
            self.video_started.set()
            await self.release_video.wait()
            return await super().StreamVideo(request_iterator, context)

    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=20, duration_seconds=0.2
    )
    server: BackpressuredVideoServer = BackpressuredVideoServer()
    await server.start()
    node: SyntheticNode = SyntheticNode(
        port=server.port,
        fps=20,
        imu_rate=100,
        loop_count=5,
        samples=samples,
        streams="video,imu",
    )
    await node.start()
    await asyncio.wait_for(server.video_started.wait(), timeout=5.0)
    await wait_until(
        lambda: server.health.nodes["synthetic-cam"].streams.get(IMU_MOTION) is not None
        and server.health.nodes["synthetic-cam"].streams[IMU_MOTION].sample_count >= 5,
    )
    assert server.health.nodes["synthetic-cam"].sample_count == 0
    server.release_video.set()
    await node.close()
    await server.stop()
