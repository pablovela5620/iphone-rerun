"""Behavioral tests for the V6 gRPC coordinator."""

import asyncio
import contextlib
import math
import threading
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Any

import grpc
import pytest

from iphone_rerun.association import FrameAssociator
from iphone_rerun.node_health import (
    CalibrationLedger,
    CoordinatorHealth,
    NodeHealth,
    StreamHealth,
)
from iphone_rerun.observations import ObservedIdentity, read_live_observations
from iphone_rerun.server import CoordinatorServer
from iphone_rerun.samples import (
    MotionAttitudeEvent,
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.streams import (
    CameraMode,
    CONFIDENCE_ARKIT,
    DEPTH_ARKIT,
    DEPTH_LIDAR,
    IMU_MOTION,
    POSE_ARKIT,
    POSE_MOTION,
    VIDEO_ULTRAWIDE,
    VIDEO_WIDE,
)
from iphone_rerun.status import AppliedStreamStatus, CaptureStatus
from iphone_rerun.v1 import (
    calibration_pb2,
    capability_pb2,
    common_pb2,
    control_pb2,
    depth_pb2,
    imu_pb2,
    pose_pb2,
    service_pb2_grpc,
    video_pb2,
)
from support import (
    PeerContext,
    calibration_report,
    live_control,
    pose_sample,
    sample_identity,
    video_sample,
)


def test_health_snapshot_never_reports_idle_with_an_active_capture() -> None:
    """Aggregate state and capture status come from one atomic snapshot."""
    coordinator: CoordinatorServer = CoordinatorServer()
    coordinator.health_store.seed_node(
        NodeHealth(session_id=coordinator.session_id, node_id="phone-1")
    )
    capture_status: CaptureStatus = CaptureStatus(False, None, "capture")
    coordinator.health_store.attach_capture_hooks(
        status_locked=lambda: capture_status,
        adopt_node_locked=lambda _node_id, _recording_id: None,
        note_recording_locked=lambda _recording_id: None,
        note_estimate_locked=lambda _node_id, _estimate, _receive_ns: None,
    )
    finished: threading.Event = threading.Event()

    def toggle_capture() -> None:
        nonlocal capture_status
        for index in range(20_000):
            with coordinator.health_store.lock:
                capture_status = CaptureStatus(
                    active=index % 2 == 0,
                    started_at=1.0 if index % 2 == 0 else None,
                    capture_id="capture",
                )
            if index % 100 == 0:
                time.sleep(0)
        finished.set()

    writer: threading.Thread = threading.Thread(target=toggle_capture)
    writer.start()
    impossible_snapshots: list[bool] = []
    while not finished.is_set():
        snapshot: CoordinatorHealth = coordinator.health
        impossible_snapshots.append(
            snapshot.state == "idle" and snapshot.capture.active
        )
    writer.join(timeout=1.0)

    assert not any(impossible_snapshots)


@pytest.mark.anyio
async def test_video_from_peer_superseded_by_new_control_is_rejected(
    coordinator: CoordinatorServer,
) -> None:
    """An RPC started by the old channel cannot send after reconnect."""
    first_channel: grpc.aio.Channel = grpc.aio.insecure_channel(
        f"127.0.0.1:{coordinator.port}",
        options=(("grpc.use_local_subchannel_pool", 1),),
    )
    second_channel: grpc.aio.Channel = grpc.aio.insecure_channel(
        f"127.0.0.1:{coordinator.port}",
        options=(("grpc.use_local_subchannel_pool", 1),),
    )
    first_stub = service_pb2_grpc.CoordinatorServiceStub(first_channel)
    second_stub = service_pb2_grpc.CoordinatorServiceStub(second_channel)
    first_sample_seen: asyncio.Event = asyncio.Event()
    coordinator.data_streams.on_sample = lambda _event: first_sample_seen.set()
    try:
        async with live_control(first_stub):
            video_call: Any = first_stub.StreamVideo()
            await video_call.write(video_sample(coordinator.session_id, sequence=1))
            await asyncio.wait_for(first_sample_seen.wait(), timeout=1.0)
            async with live_control(second_stub):
                await video_call.write(video_sample(coordinator.session_id, sequence=2))
                await video_call.done_writing()
                with pytest.raises(grpc.aio.AioRpcError) as raised:
                    await video_call
                assert raised.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    finally:
        await first_channel.close()
        await second_channel.close()


@pytest.mark.anyio
async def test_video_rpc_is_fenced_when_same_channel_replaces_control(
    coordinator: CoordinatorServer,
) -> None:
    """A same-peer replacement Control generation aborts the old data RPC."""
    channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"127.0.0.1:{coordinator.port}")
    stub = service_pb2_grpc.CoordinatorServiceStub(channel)
    first_seen: asyncio.Event = asyncio.Event()
    coordinator.data_streams.on_sample = lambda _event: first_seen.set()

    video_call: Any | None = None
    try:
        async with AsyncExitStack() as controls:
            await controls.enter_async_context(live_control(
                stub,
                camera="arkit-rgb",
                stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
                writable=True,
            ))
            video_call = stub.StreamVideo()
            await video_call.write(video_sample(coordinator.session_id, sequence=1, stream_id=VIDEO_WIDE))
            await asyncio.wait_for(first_seen.wait(), timeout=1.0)
            await controls.enter_async_context(live_control(
                stub,
                camera="rear-dual",
                stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
                writable=True,
            ))
            await video_call.write(video_sample(coordinator.session_id, sequence=2, stream_id=VIDEO_WIDE))
            await video_call.done_writing()
            with pytest.raises(grpc.aio.AioRpcError) as raised:
                await video_call
            assert raised.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    finally:
        if video_call is not None:
            video_call.cancel()
        await channel.close()


@pytest.mark.anyio
async def test_recording_status_transition_persists_unique_observation_sidecars(
    coordinator: CoordinatorServer,
) -> None:
    """Stopping or replacing a recording durably snapshots its live identities."""
    first_identity = ObservedIdentity("phone-1", VIDEO_ULTRAWIDE, 1, 1, 1, 10)
    second_identity = ObservedIdentity("phone-1", VIDEO_ULTRAWIDE, 2, 1, 1, 20)
    coordinator.health_store.seed_node(
        NodeHealth(session_id=coordinator.session_id, node_id="phone-1"),
        CalibrationLedger(node_id="phone-1", session_id=coordinator.session_id),
    )

    def apply_status(status: control_pb2.NodeStatus) -> None:
        recording_id: str = coordinator.health_store.apply_status("phone-1", status)
        coordinator.data_streams.persist_live_observations(recording_id)

    apply_status(control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        recording=control_pb2.RecordingState(recording_id="recording-a", active=True),
    ))
    coordinator.data_streams.replace_observations("recording-a", {first_identity})

    apply_status(control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_READY,
        recording=control_pb2.RecordingState(recording_id="recording-a", active=False),
    ))
    apply_status(control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        recording=control_pb2.RecordingState(recording_id="recording-b", active=True),
    ))
    coordinator.data_streams.replace_observations("recording-b", {second_identity})
    apply_status(control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        recording=control_pb2.RecordingState(recording_id="recording-c", active=True),
    ))
    coordinator.data_streams.persist_live_observations("recording-a")

    first = read_live_observations(
        coordinator.data_streams.observation_root / f"{coordinator.session_id}-recording-a.json"
    )
    second = read_live_observations(
        coordinator.data_streams.observation_root / f"{coordinator.session_id}-recording-b.json"
    )
    assert first is not None and first.identities == [first_identity]
    assert second is not None and second.identities == [second_identity]


@pytest.mark.anyio
async def test_second_control_supersedes_first_and_owns_state_and_auto_start(
    coordinator: CoordinatorServer,
) -> None:
    """Only the newest Control RPC can receive commands or mutate health."""
    channels: list[grpc.aio.Channel] = [
        grpc.aio.insecure_channel(
            f"127.0.0.1:{coordinator.port}",
            options=(("grpc.use_local_subchannel_pool", 1),),
        )
        for _index in range(2)
    ]
    stubs: list[service_pb2_grpc.CoordinatorServiceStub] = [
        service_pb2_grpc.CoordinatorServiceStub(channel) for channel in channels
    ]

    async def hello(call: Any, node_id: str) -> control_pb2.Command:
        await call.write(
            control_pb2.NodeMessage(
                hello=control_pb2.NodeHello(
                    protocol_version=control_pb2.PROTOCOL_VERSION_6,
                    node_id=node_id,
                )
            )
        )
        welcome: control_pb2.CoordinatorMessage = await call.read()
        command: control_pb2.CoordinatorMessage = await call.read()
        while command.WhichOneof("msg") == "configure":
            # Skip the welcome-time depth auto-enable configure.
            command = await call.read()
        assert welcome.WhichOneof("msg") == "welcome"
        assert command.command.type == control_pb2.COMMAND_TYPE_START
        return command.command

    first_call: Any = stubs[0].Control()
    second_call: Any = stubs[1].Control()
    try:
        first_command: control_pb2.Command = await hello(first_call, "phone-1")
        second_command: control_pb2.Command = await hello(second_call, "phone-1")
        await second_call.write(
            control_pb2.NodeMessage(
                status=control_pb2.NodeStatus(
                    state=control_pb2.NODE_STATE_STREAMING,
                    stream_epoch=20,
                    last_sequence=200,
                )
            )
        )
        await asyncio.sleep(0.01)
        # The coordinator may have already torn down the superseded stream, in
        # which case these stale writes fail outright — equally proof they
        # cannot mutate health.
        with contextlib.suppress(Exception):
            await first_call.write(
                control_pb2.NodeMessage(
                    status=control_pb2.NodeStatus(
                        state=control_pb2.NODE_STATE_ERROR,
                        stream_epoch=10,
                        last_sequence=100,
                        last_error="stale",
                    )
                )
            )
            await first_call.write(
                control_pb2.NodeMessage(
                    ack=control_pb2.CommandAck(
                        command_id=first_command.command_id,
                        applied_state=control_pb2.NODE_STATE_ERROR,
                        error="stale ack",
                    )
                )
            )
        await second_call.write(
            control_pb2.NodeMessage(
                ack=control_pb2.CommandAck(
                    command_id=second_command.command_id,
                    applied_state=control_pb2.NODE_STATE_STREAMING,
                )
            )
        )
        await asyncio.sleep(0.01)

        health: NodeHealth = coordinator.health.nodes["phone-1"]
        assert health.node_id == "phone-1"
        assert health.state == "streaming"
        assert health.stream_epoch == 20
        assert health.last_sequence == 200
        assert health.last_error == ""
        assert health.last_ack_state == control_pb2.NODE_STATE_STREAMING
    finally:
        first_call.cancel()
        second_call.cancel()
        for channel in channels:
            await channel.close()


@pytest.mark.anyio
async def test_superseded_control_cannot_misroute_its_auto_start() -> None:
    """A paused old handshake cannot enqueue START onto the new queue."""
    coordinator: CoordinatorServer = CoordinatorServer(auto_start=True)
    requests_finished: asyncio.Event = asyncio.Event()

    async def messages(node_id: str) -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
                node_id=node_id,
            )
        )
        await requests_finished.wait()

    first_responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages("phone-1"),
        PeerContext("peer-old"),
    )
    second_responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages("phone-1"),
        PeerContext("peer-new"),
    )
    try:
        assert (await anext(first_responses)).WhichOneof("msg") == "welcome"
        assert (await anext(second_responses)).WhichOneof("msg") == "welcome"
        second_command: control_pb2.CoordinatorMessage = await anext(second_responses)
        assert second_command.command.type == control_pb2.COMMAND_TYPE_START
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(first_responses), timeout=0.2)
    finally:
        requests_finished.set()
        await first_responses.aclose()
        await second_responses.aclose()


@pytest.mark.anyio
async def test_pending_commands_are_cleared_when_control_ends(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """An unacknowledged command is discarded with its Control RPC."""
    call: Any = coordinator_stub.Control()
    await call.write(
        control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
                node_id="phone-1",
            )
        )
    )
    await call.read()
    command_message: control_pb2.CoordinatorMessage = await call.read()
    while command_message.WhichOneof("msg") == "configure":
        # Skip the welcome-time depth auto-enable configure.
        command_message = await call.read()
    command_id: str = command_message.command.command_id
    assert any(
        command_id in connection.pending_commands
        for connection in coordinator.node_registry.connections()
    )

    await call.done_writing()
    response: Any = await call.read()
    while response is not grpc.aio.EOF:
        response = await call.read()
    assert all(
        command_id not in connection.pending_commands
        for connection in coordinator.node_registry.connections()
    )


@pytest.mark.anyio
async def test_protocol_version_mismatch_aborts_with_both_versions(
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A mismatched hello fails clearly instead of negotiating."""

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
                node_id="phone-1",
            )
        )

    call = coordinator_stub.Control(messages())
    with pytest.raises(grpc.aio.AioRpcError) as raised:
        await call.read()
    assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert str(control_pb2.PROTOCOL_VERSION_5) in raised.value.details()
    assert str(control_pb2.PROTOCOL_VERSION_6) in raised.value.details()


@pytest.mark.anyio
async def test_time_ping_and_pong_are_recorded(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A sent ping and its returned node timestamps form one raw NTP sample."""
    async with live_control(coordinator_stub, writable=True) as call:
        start_message: control_pb2.CoordinatorMessage = await call.read()
        while start_message.WhichOneof("msg") == "configure":
            # Skip the welcome-time depth auto-enable configure.
            start_message = await call.read()
        assert start_message.WhichOneof("msg") == "command"
        before_send_ns: int = time.monotonic_ns()
        ping_id: str = await coordinator.send_time_ping()
        ping_message: control_pb2.CoordinatorMessage = await call.read()
        while ping_message.time_ping.ping_id != ping_id:
            ping_message = await call.read()
        after_send_ns: int = time.monotonic_ns()

        assert ping_message.WhichOneof("msg") == "time_ping"
        assert ping_message.time_ping.ping_id == ping_id
        assert before_send_ns <= ping_message.time_ping.coordinator_send_ns <= after_send_ns

        node_receive_ns: int = ping_message.time_ping.coordinator_send_ns + 10
        node_send_ns: int = node_receive_ns + 20
        await call.write(control_pb2.NodeMessage(time_pong=control_pb2.TimePong(
            ping_id=ping_id,
            coordinator_send_ns=ping_message.time_ping.coordinator_send_ns,
            node_receive_ns=node_receive_ns,
            node_send_ns=node_send_ns,
        )))
        for _attempt in range(100):
            if coordinator.health.nodes["phone-1"].sync.synchronized:
                break
            await asyncio.sleep(0.01)
        sync = coordinator.health.nodes["phone-1"].sync
        mapping = coordinator.clock_registry.sync("phone-1")
        assert sync.synchronized is True
        assert mapping is not None and mapping.offset_ns == sync.offset_ns


@pytest.mark.anyio
async def test_video_ingest_emits_domain_events_summary_and_health(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Accepted protobuf samples cross the boundary as domain events."""
    events: list[VideoSampleEvent] = []
    coordinator.data_streams.on_sample = events.append

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id, sequence=1, keyframe=True)
        yield video_sample(coordinator.session_id, sequence=3)

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    health: NodeHealth = coordinator.health.nodes["phone-1"]
    assert summary.received_count == 2
    assert [event.sequence for event in events] == [1, 3]
    assert all(isinstance(event, VideoSampleEvent) for event in events)
    assert health.sample_count == 2
    assert health.keyframe_count == 1
    assert health.last_sequence == 3
    assert health.observed_drops == 1
    assert health.capture_to_send_ms_mean == pytest.approx(3.0)


@pytest.mark.anyio
async def test_pose_ingest_emits_domain_events_summary_and_gap_health(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Pose transport mirrors video identity and sequence-gap accounting."""
    events: list[PoseSampleEvent] = []
    coordinator.data_streams.on_pose = events.append

    async def samples() -> AsyncIterator[pose_pb2.PoseSample]:
        yield pose_sample(coordinator.session_id, sequence=1)
        yield pose_sample(coordinator.session_id, sequence=3)

    async with live_control(coordinator_stub, camera="arkit-rgb"):
        summary: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(
            samples()
        )

    assert summary.received_count == 2
    assert [event.sequence for event in events] == [1, 3]
    assert all(isinstance(event, PoseSampleEvent) for event in events)
    assert events[-1].translation == (1.0, 2.0, 3.0)
    assert events[-1].quaternion_xyzw == (0.0, 2**-0.5, 0.0, 2**-0.5)
    assert events[-1].intrinsics_fx_fy_cx_cy == (1500.0, 1500.0, 960.0, 540.0)
    assert events[-1].resolution_wh == (1920, 1080)
    health: NodeHealth = coordinator.health.nodes["phone-1"]
    assert health.stream_epoch == 0
    assert health.last_sequence == 0
    assert health.sample_count == 0
    assert health.keyframe_count == 0
    assert health.last_sample_monotonic is None
    assert health.approx_rate_hz == 0.0
    assert health.observed_drops == 1
    assert health.streams[POSE_ARKIT].sample_count == 2
    assert health.streams[POSE_ARKIT].last_sequence == 3
    assert health.streams[POSE_ARKIT].observed_drops == 1


def test_association_accounting_reaches_node_health() -> None:
    """Verification counters are visible without controlling sample logging."""
    coordinator: CoordinatorServer = CoordinatorServer()
    coordinator.health_store.seed_node(
        NodeHealth(session_id=coordinator.session_id, node_id="phone-1")
    )
    associator: FrameAssociator = FrameAssociator(max_pending=1)
    associator.add_video(
        VideoSampleEvent(
            node_id="phone-1",
            stream_id=VIDEO_ULTRAWIDE,
            session_id="session",
            stream_epoch=1,
            sequence=1,
            capture_id=1,
            source_timestamp_ns=1,
            clock_domain_id="clock",
            receive_monotonic=1.0,
            keyframe=True,
            codec_config_id=1,
            payload=b"frame",
            send_timestamp_ns=2,
        )
    )

    coordinator.record_association_stats(associator.snapshot())

    health: NodeHealth = coordinator.health.nodes["phone-1"]
    assert health.association_matches == 0
    assert health.association_video_orphans == 1
    assert health.association_pose_orphans == 0


@pytest.mark.anyio
async def test_slow_sample_consumer_is_serial_and_backpressured(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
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

    coordinator.data_streams.on_sample = consume

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        for sequence in range(1, 51):
            yield video_sample(coordinator.session_id, sequence=sequence)

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    assert summary.received_count == 50
    assert sequences == list(range(1, 51))
    assert maximum_active_callbacks == 1


@pytest.mark.anyio
async def test_configuration_ack_is_token_gated_and_truthful(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Only the matching live configuration command can update health."""
    call: Any = coordinator_stub.Control()
    await call.write(
        control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
                node_id="phone-1",
                capabilities=capability_pb2.NodeCapabilities(
                    streams=[
                        capability_pb2.StreamCapability(stream_id=VIDEO_ULTRAWIDE, supported=True),
                        capability_pb2.StreamCapability(
                            stream_id=DEPTH_ARKIT,
                            supported=False,
                            detail="no LiDAR/sceneDepth on this device",
                        ),
                    ]
                ),
            )
        )
    )
    await call.read()
    await call.read()
    command_id: str = await coordinator.request_configuration(
        {VIDEO_ULTRAWIDE: True, DEPTH_ARKIT: True}
    )
    configure_message: control_pb2.CoordinatorMessage = await call.read()
    while (
        configure_message.WhichOneof("msg") != "configure"
        or configure_message.configure.command_id != command_id
    ):
        # The welcome-time depth auto-enable emits its own configure first.
        configure_message = await call.read()
    await call.write(
        control_pb2.NodeMessage(
            configure_ack=control_pb2.ConfigureAck(
                command_id="unrelated",
                applied=capability_pb2.AppliedConfiguration(
                    streams=[capability_pb2.AppliedStreamConfig(stream_id=DEPTH_ARKIT, enabled=True, supported=True)]
                ),
            )
        )
    )
    await asyncio.sleep(0.01)
    assert coordinator.health.nodes["phone-1"].applied_configuration == {}
    await call.write(
        control_pb2.NodeMessage(
            configure_ack=control_pb2.ConfigureAck(
                command_id=command_id,
                applied=capability_pb2.AppliedConfiguration(
                    streams=[
                        capability_pb2.AppliedStreamConfig(stream_id=VIDEO_ULTRAWIDE, enabled=True, supported=True),
                        capability_pb2.AppliedStreamConfig(
                            stream_id=DEPTH_ARKIT,
                            enabled=False,
                            supported=False,
                            detail="no LiDAR/sceneDepth on this device",
                        ),
                    ]
                ),
            )
        )
    )
    await asyncio.sleep(0.01)
    health: NodeHealth = coordinator.health.nodes["phone-1"]
    assert health.capabilities[DEPTH_ARKIT].supported is False
    assert health.applied_configuration[DEPTH_ARKIT].enabled is False
    assert health.applied_configuration[VIDEO_ULTRAWIDE].enabled is True
    call.cancel()


@pytest.mark.anyio
async def test_new_hello_clears_connection_owned_applied_state_and_telemetry() -> None:
    """A reconnect exposes no applied or reported state from the old node."""
    coordinator: CoordinatorServer = CoordinatorServer(auto_start=False)
    seeded_health: NodeHealth = NodeHealth(
        session_id=coordinator.session_id,
        node_id="new-phone",
        applied_configuration={
            DEPTH_ARKIT: AppliedStreamStatus(
                enabled=True,
                supported=True,
                detail="",
            )
        },
        streams={DEPTH_ARKIT: StreamHealth(sample_count=3)},
    )
    coordinator.health_store.seed_node(seeded_health)

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
                node_id="new-phone",
                camera=CameraMode.ULTRAWIDE,
                capabilities=capability_pb2.NodeCapabilities(
                    streams=[
                        capability_pb2.StreamCapability(
                            stream_id=VIDEO_ULTRAWIDE,
                            supported=True,
                        )
                    ]
                ),
            )
        )

    responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages(), PeerContext("peer-new")
    )
    assert (await anext(responses)).WhichOneof("msg") == "welcome"
    health: NodeHealth = coordinator.health.nodes["new-phone"]
    assert health.node_id == "new-phone"
    assert health.applied_configuration == {}
    assert health.streams == {}
    await responses.aclose()
