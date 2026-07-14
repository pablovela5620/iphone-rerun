"""Behavioral tests for the V1 gRPC coordinator."""

import time
from collections.abc import AsyncIterator

import grpc
import pytest

from iphone_rerun.server import CoordinatorServer
from iphone_rerun.samples import VideoSampleEvent
from iphone_rerun.v1 import common_pb2, control_pb2, service_pb2_grpc, video_pb2


def video_sample(
    session_id: str,
    sequence: int = 1,
    epoch: int = 1,
    keyframe: bool = False,
) -> video_pb2.VideoSample:
    """Build one complete protobuf sample for transport tests."""
    return video_pb2.VideoSample(
        identity=common_pb2.SampleIdentity(
            node_id="phone-1",
            stream_id="video/rear",
            session_id=session_id,
            stream_epoch=epoch,
            sequence=sequence,
            capture_id=sequence,
            source_timestamp_ns=1_000_000_000 + sequence,
            clock_domain_id="test-clock",
        ),
        keyframe=keyframe,
        codec_config_id=7,
        send_timestamp_ns=1_003_000_000 + sequence,
        payload=b"annex-b",
    )


@pytest.mark.anyio
async def test_control_handshake_returns_process_session_and_auto_start() -> None:
    """A valid hello receives Welcome followed by the automatic START."""
    server: CoordinatorServer = CoordinatorServer(host="127.0.0.1", port=0)
    await server.start()
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{server.port}")
    stub: service_pb2_grpc.CoordinatorServiceStub = service_pb2_grpc.CoordinatorServiceStub(channel)

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_1,
                node_id="phone-1",
                model="iPhone",
                camera="rear",
            )
        )

    call = stub.Control(messages())
    welcome_message: control_pb2.CoordinatorMessage = await call.read()
    command_message: control_pb2.CoordinatorMessage = await call.read()

    assert welcome_message.welcome.session_id == server.session_id
    assert welcome_message.welcome.protocol_version == control_pb2.PROTOCOL_VERSION_1
    assert command_message.command.type == control_pb2.COMMAND_TYPE_START
    assert command_message.command.command_id
    assert server.health.node_id == "phone-1"
    await channel.close()
    await server.stop()


@pytest.mark.anyio
async def test_protocol_version_mismatch_aborts_with_both_versions() -> None:
    """A mismatched hello fails clearly instead of negotiating."""
    server: CoordinatorServer = CoordinatorServer(host="127.0.0.1", port=0)
    await server.start()
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{server.port}")
    stub: service_pb2_grpc.CoordinatorServiceStub = service_pb2_grpc.CoordinatorServiceStub(channel)

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(protocol_version=99, node_id="phone-1")
        )

    call = stub.Control(messages())
    with pytest.raises(grpc.aio.AioRpcError) as raised:
        await call.read()
    assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "99" in raised.value.details()
    assert str(control_pb2.PROTOCOL_VERSION_1) in raised.value.details()
    await channel.close()
    await server.stop()


@pytest.mark.anyio
async def test_video_ingest_emits_domain_events_summary_and_health() -> None:
    """Accepted protobuf samples cross the boundary as domain events."""
    events: list[VideoSampleEvent] = []
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, on_sample=events.append
    )
    await server.start()
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{server.port}")
    stub: service_pb2_grpc.CoordinatorServiceStub = service_pb2_grpc.CoordinatorServiceStub(channel)

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(server.session_id, sequence=1, keyframe=True)
        yield video_sample(server.session_id, sequence=3)

    summary: video_pb2.VideoStreamSummary = await stub.StreamVideo(samples())
    health = server.health
    assert summary.received_count == 2
    assert [event.sequence for event in events] == [1, 3]
    assert all(isinstance(event, VideoSampleEvent) for event in events)
    assert health.sample_count == 2
    assert health.keyframe_count == 1
    assert health.last_sequence == 3
    assert health.observed_drops == 1
    assert health.capture_to_send_ms_mean == pytest.approx(3.0)
    await channel.close()
    await server.stop()


@pytest.mark.anyio
async def test_old_session_is_counted_as_drop_but_not_accepted() -> None:
    """A delayed sample from a dead coordinator session is nonfatal."""
    events: list[VideoSampleEvent] = []
    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, on_sample=events.append
    )
    await server.start()
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{server.port}")
    stub: service_pb2_grpc.CoordinatorServiceStub = service_pb2_grpc.CoordinatorServiceStub(channel)

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample("old-session")

    summary: video_pb2.VideoStreamSummary = await stub.StreamVideo(samples())
    assert summary.received_count == 0
    assert events == []
    assert server.health.observed_drops == 1
    await channel.close()
    await server.stop()


@pytest.mark.anyio
async def test_epoch_regression_within_video_rpc_is_rejected() -> None:
    """A single transport connection cannot move backward to an old epoch."""
    server: CoordinatorServer = CoordinatorServer(host="127.0.0.1", port=0)
    await server.start()
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{server.port}")
    stub: service_pb2_grpc.CoordinatorServiceStub = service_pb2_grpc.CoordinatorServiceStub(channel)

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(server.session_id, epoch=2)
        yield video_sample(server.session_id, epoch=1)

    with pytest.raises(grpc.aio.AioRpcError) as raised:
        await stub.StreamVideo(samples())
    assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "epoch regressed" in raised.value.details()
    await channel.close()
    await server.stop()


@pytest.mark.anyio
async def test_slow_sample_consumer_is_serial_and_backpressured() -> None:
    """A slow callback cannot create an unbounded set of delivery tasks."""
    active_callbacks: int = 0
    maximum_active_callbacks: int = 0
    sequences: list[int] = []

    def consume(event: VideoSampleEvent) -> None:
        nonlocal active_callbacks, maximum_active_callbacks
        active_callbacks += 1
        maximum_active_callbacks = max(maximum_active_callbacks, active_callbacks)
        time.sleep(0.001)
        sequences.append(event.sequence)
        active_callbacks -= 1

    server: CoordinatorServer = CoordinatorServer(
        host="127.0.0.1", port=0, on_sample=consume
    )
    await server.start()
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{server.port}")
    stub: service_pb2_grpc.CoordinatorServiceStub = service_pb2_grpc.CoordinatorServiceStub(channel)

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        for sequence in range(1, 51):
            yield video_sample(server.session_id, sequence=sequence)

    summary: video_pb2.VideoStreamSummary = await stub.StreamVideo(samples())
    assert summary.received_count == 50
    assert sequences == list(range(1, 51))
    assert maximum_active_callbacks == 1
    await channel.close()
    await server.stop()
