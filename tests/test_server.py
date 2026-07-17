"""Behavioral tests for the V4 gRPC coordinator."""

import asyncio
import math
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import grpc
import pytest

from iphone_rerun.association import FrameAssociator
from iphone_rerun.node_health import StreamHealth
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
from iphone_rerun.status import AppliedStreamStatus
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


class PeerContext:
    """Minimal valid gRPC context for direct service-stream scheduling tests."""

    def __init__(self, peer: str) -> None:
        self._peer: str = peer

    def peer(self) -> str:
        """Return this synthetic transport's peer identity."""
        return self._peer


@asynccontextmanager
async def live_control(
    stub: service_pb2_grpc.CoordinatorServiceStub,
    video_stream_id: str = VIDEO_ULTRAWIDE,
    video_stream_ids: tuple[str, ...] | None = None,
    camera: str = "rear",
    extra_stream_ids: tuple[str, ...] = (),
) -> AsyncIterator[None]:
    """Keep one valid Control RPC alive for an RPC test."""
    finished: asyncio.Event = asyncio.Event()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
                node_id="phone-1",
                model="iPhone",
                camera=camera,
                recording=control_pb2.RecordingState(
                    recording_id="recording-1",
                    active=True,
                    segment_index=7,
                ),
                capabilities=capability_pb2.NodeCapabilities(
                    streams=[
                        capability_pb2.StreamCapability(stream_id=stream_id, supported=True)
                        for stream_id in (
                            *(video_stream_ids or (video_stream_id,)), POSE_ARKIT, IMU_MOTION,
                            DEPTH_ARKIT, CONFIDENCE_ARKIT, *extra_stream_ids,
                        )
                    ]
                ),
            )
        )
        await finished.wait()

    call: Any = stub.Control(messages())
    welcome: control_pb2.CoordinatorMessage = await call.read()
    assert welcome.WhichOneof("msg") == "welcome"
    try:
        yield
    finally:
        finished.set()
        call.cancel()


def video_sample(
    session_id: str,
    sequence: int = 1,
    epoch: int = 1,
    keyframe: bool = False,
    capture_id: int | None = None,
    stream_id: str = VIDEO_ULTRAWIDE,
    source_timestamp_ns: int | None = None,
) -> video_pb2.VideoSample:
    """Build one complete protobuf sample for transport tests."""
    return video_pb2.VideoSample(
        identity=common_pb2.SampleIdentity(
            node_id="phone-1",
            stream_id=stream_id,
            session_id=session_id,
            stream_epoch=epoch,
            sequence=sequence,
            capture_id=sequence if capture_id is None else capture_id,
            source_timestamp_ns=(
                1_000_000_000 + sequence
                if source_timestamp_ns is None
                else source_timestamp_ns
            ),
            clock_domain_id="test-clock",
        ),
        keyframe=keyframe,
        codec_config_id=7,
        send_timestamp_ns=1_003_000_000 + sequence,
        payload=b"annex-b",
    )


def pose_sample(
    session_id: str,
    sequence: int = 1,
    epoch: int = 1,
    capture_id: int | None = None,
    stream_id: str = POSE_ARKIT,
) -> pose_pb2.PoseSample:
    """Build one complete pose sample for transport tests."""
    is_motion: bool = stream_id == POSE_MOTION
    return pose_pb2.PoseSample(
        identity=common_pb2.SampleIdentity(
            node_id="phone-1",
            stream_id=stream_id,
            session_id=session_id,
            stream_epoch=epoch,
            sequence=sequence,
            capture_id=sequence if capture_id is None else capture_id,
            source_timestamp_ns=1_000_000_000 + sequence,
            clock_domain_id="test-clock",
        ),
        pose=pose_pb2.CameraPose(
            translation_x=0.0 if is_motion else 1.0,
            translation_y=0.0 if is_motion else 2.0,
            translation_z=0.0 if is_motion else 3.0,
            quaternion_y=2**-0.5,
            quaternion_w=2**-0.5,
        ),
        intrinsics=pose_pb2.CameraIntrinsics(
            fx=1500.0,
            fy=1500.0,
            cx=960.0,
            cy=540.0,
            width=1920,
            height=1080,
        ),
    )


def sample_identity(
    session_id: str,
    stream_id: str,
    sequence: int = 1,
    epoch: int = 1,
    capture_id: int | None = None,
) -> common_pb2.SampleIdentity:
    """Build a complete identity for a V4 sensor stream."""
    return common_pb2.SampleIdentity(
        node_id="phone-1",
        stream_id=stream_id,
        session_id=session_id,
        stream_epoch=epoch,
        sequence=sequence,
        capture_id=sequence if capture_id is None else capture_id,
        source_timestamp_ns=1_000_000_000 + sequence,
        clock_domain_id="mach_absolute",
    )


@pytest.mark.anyio
async def test_video_without_live_control_is_rejected(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Video cannot be ingested before its channel owns Control."""

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id)

    with pytest.raises(grpc.aio.AioRpcError) as raised:
        await coordinator_stub.StreamVideo(samples())
    assert raised.value.code() == grpc.StatusCode.FAILED_PRECONDITION


@pytest.mark.anyio
async def test_pose_without_live_control_is_rejected(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Pose cannot be ingested before its channel owns Control."""

    async def samples() -> AsyncIterator[pose_pb2.PoseSample]:
        yield pose_sample(coordinator.session_id)

    with pytest.raises(grpc.aio.AioRpcError) as raised:
        await coordinator_stub.StreamPoses(samples())
    assert raised.value.code() == grpc.StatusCode.FAILED_PRECONDITION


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
    coordinator._on_sample = lambda _event: first_sample_seen.set()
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
    coordinator._on_sample = lambda _event: first_seen.set()

    async def open_control(camera: str) -> Any:
        call: Any = stub.Control()
        await call.write(control_pb2.NodeMessage(hello=control_pb2.NodeHello(
            protocol_version=control_pb2.PROTOCOL_VERSION_5,
            node_id="phone-1",
            camera=camera,
            capabilities=capability_pb2.NodeCapabilities(streams=[
                capability_pb2.StreamCapability(stream_id=VIDEO_WIDE, supported=True),
                capability_pb2.StreamCapability(stream_id=VIDEO_ULTRAWIDE, supported=True),
            ]),
        )))
        assert (await call.read()).WhichOneof("msg") == "welcome"
        return call

    first_control: Any = await open_control("arkit-rgb")
    video_call: Any = stub.StreamVideo()
    second_control: Any | None = None
    try:
        await video_call.write(video_sample(coordinator.session_id, sequence=1, stream_id=VIDEO_WIDE))
        await asyncio.wait_for(first_seen.wait(), timeout=1.0)
        second_control = await open_control("rear-dual")
        await video_call.write(video_sample(coordinator.session_id, sequence=2, stream_id=VIDEO_WIDE))
        await video_call.done_writing()
        with pytest.raises(grpc.aio.AioRpcError) as raised:
            await video_call
        assert raised.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    finally:
        first_control.cancel()
        if second_control is not None:
            second_control.cancel()
        video_call.cancel()
        await channel.close()
@pytest.mark.anyio
async def test_control_handshake_returns_process_session_and_auto_start(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A valid hello receives Welcome followed by the automatic START."""

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
                node_id="phone-1",
                model="iPhone",
                camera="rear",
                recording=control_pb2.RecordingState(
                    recording_id="recording-1",
                    active=True,
                    segment_index=7,
                ),
            )
        )

    call = coordinator_stub.Control(messages())
    welcome_message: control_pb2.CoordinatorMessage = await call.read()
    command_message: control_pb2.CoordinatorMessage = await call.read()

    assert welcome_message.welcome.session_id == coordinator.session_id
    assert welcome_message.welcome.protocol_version == control_pb2.PROTOCOL_VERSION_5
    assert command_message.command.type == control_pb2.COMMAND_TYPE_START
    assert command_message.command.command_id
    assert coordinator.health.node_id == "phone-1"
    assert coordinator.camera == "rear"
    assert coordinator.health.recording.recording_id == "recording-1"
    assert coordinator.health.recording.active is True
    assert coordinator.health.recording.segment_index == 7


@pytest.mark.anyio
async def test_control_handshake_does_not_start_capture_by_default() -> None:
    """A valid hello stays connected until capture is explicitly started."""
    coordinator: CoordinatorServer = CoordinatorServer()
    requests_finished: asyncio.Event = asyncio.Event()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
                node_id="phone-1",
            )
        )
        await requests_finished.wait()

    responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages(),
        PeerContext("peer-default-no-start"),
    )
    try:
        welcome: control_pb2.CoordinatorMessage = await anext(responses)
        assert welcome.WhichOneof("msg") == "welcome"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(anext(responses), timeout=0.05)
        assert coordinator.health.state != "streaming"
    finally:
        requests_finished.set()
        await responses.aclose()


@pytest.mark.anyio
async def test_start_capture_fires_capture_start_callback_once_per_command() -> None:
    """Every explicit START invokes its capture-boundary callback exactly once."""
    capture_starts: list[str] = []
    def prepare_capture(camera: str) -> bool:
        capture_starts.append(camera)
        return True

    coordinator: CoordinatorServer = CoordinatorServer(on_capture_start=prepare_capture)
    requests_finished: asyncio.Event = asyncio.Event()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
                node_id="phone-1",
                camera="rear-dual",
            )
        )
        await requests_finished.wait()

    responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages(),
        PeerContext("peer-capture-callback"),
    )
    try:
        assert (await anext(responses)).WhichOneof("msg") == "welcome"
        for expected_count in (1, 2):
            command_id: str = await coordinator.start_capture()
            command: control_pb2.CoordinatorMessage = await anext(responses)
            assert command.command.command_id == command_id
            assert command.command.type == control_pb2.COMMAND_TYPE_START
            assert len(capture_starts) == expected_count
            assert capture_starts[-1] == "rear-dual"
    finally:
        requests_finished.set()
        await responses.aclose()


@pytest.mark.anyio
async def test_slow_capture_start_callback_does_not_block_event_loop() -> None:
    """A capture boundary may wait without stalling other coordinator coroutines."""
    callback_started: threading.Event = threading.Event()
    callback_release: threading.Event = threading.Event()

    def slow_capture_start(_camera: str) -> bool:
        callback_started.set()
        callback_release.wait(timeout=1.0)
        return True

    coordinator: CoordinatorServer = CoordinatorServer(
        on_capture_start=slow_capture_start
    )
    coordinator._connection_token = "connection"
    coordinator._command_queue = asyncio.Queue()
    coordinator._pending_commands["connection"] = set()

    start_task: asyncio.Task[str] = asyncio.create_task(coordinator.start_capture())
    started_at: float = time.monotonic()
    callback_deadline: float = started_at + 0.5
    while not callback_started.is_set():
        if time.monotonic() >= callback_deadline:
            raise AssertionError("capture-start callback did not begin")
        await asyncio.sleep(0.01)
    event_loop_delay: float = time.monotonic() - started_at

    assert event_loop_delay < 0.5
    assert not start_task.done()
    callback_release.set()
    await asyncio.wait_for(start_task, timeout=0.5)


@pytest.mark.anyio
async def test_start_fails_retryably_when_control_changes_during_rotation() -> None:
    """Manual START never enters a queue superseded during its executor await."""
    coordinator: CoordinatorServer

    def supersede_connection(_camera: str) -> bool:
        coordinator._connection_token = "new-connection"
        coordinator._command_queue = asyncio.Queue()
        return True

    coordinator = CoordinatorServer(on_capture_start=supersede_connection)
    old_queue: asyncio.Queue[control_pb2.CoordinatorMessage] = asyncio.Queue()
    coordinator._connection_token = "old-connection"
    coordinator._command_queue = old_queue
    coordinator._pending_commands["old-connection"] = set()

    with pytest.raises(RuntimeError, match="connection changed.*retry"):
        await coordinator.start_capture()
    assert old_queue.empty()


@pytest.mark.anyio
async def test_failed_capture_preparation_does_not_enqueue_start_and_can_retry() -> None:
    """A failed recording boundary surfaces a retry and a healthy retry starts."""
    outcomes: list[bool] = [False, True]

    def prepare_capture(_camera: str) -> bool:
        return outcomes.pop(0)

    coordinator: CoordinatorServer = CoordinatorServer(on_capture_start=prepare_capture)
    command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] = asyncio.Queue()
    coordinator._connection_token = "connection"
    coordinator._command_queue = command_queue
    coordinator._pending_commands["connection"] = set()

    with pytest.raises(RuntimeError, match="preparation failed.*retry"):
        await coordinator.start_capture()
    assert command_queue.empty()
    assert coordinator._pending_commands["connection"] == set()

    command_id: str = await coordinator.start_capture()
    command: control_pb2.CoordinatorMessage = command_queue.get_nowait()
    assert command.command.command_id == command_id
    assert command.command.type == control_pb2.COMMAND_TYPE_START


@pytest.mark.anyio
async def test_failed_auto_start_preparation_does_not_enqueue_command() -> None:
    """Auto-start closes after failed preparation without sending START."""
    coordinator: CoordinatorServer = CoordinatorServer(
        on_capture_start=lambda _camera: False,
        auto_start=True,
    )

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(hello=control_pb2.NodeHello(
            protocol_version=control_pb2.PROTOCOL_VERSION_5,
            node_id="phone-1",
            camera="rear-dual",
        ))
        await asyncio.Event().wait()

    responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages(), PeerContext("same-peer")
    )
    assert (await anext(responses)).WhichOneof("msg") == "welcome"
    with pytest.raises(StopAsyncIteration):
        await anext(responses)
    assert all(not pending for pending in coordinator._pending_commands.values())


@pytest.mark.anyio
async def test_calibration_control_message_updates_health_and_sink(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A valid rig report reaches typed health and the calibration sink."""
    events: list[CalibrationEvent] = []
    coordinator._on_calibration = events.append
    call: Any = coordinator_stub.Control()
    await call.write(control_pb2.NodeMessage(hello=control_pb2.NodeHello(
        protocol_version=control_pb2.PROTOCOL_VERSION_5,
        node_id="phone-1",
        camera="rear-dual",
        capabilities=capability_pb2.NodeCapabilities(streams=[
            capability_pb2.StreamCapability(stream_id=VIDEO_WIDE, supported=True),
            capability_pb2.StreamCapability(stream_id=VIDEO_ULTRAWIDE, supported=True),
        ]),
    )))
    assert (await call.read()).WhichOneof("msg") == "welcome"
    assert (await call.read()).WhichOneof("msg") == "command"
    transform: tuple[float, ...] = (
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        -0.014, 0.0, 0.0, 1.0,
    )
    await call.write(control_pb2.NodeMessage(status=control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        stream_epoch=3,
    )))
    await call.write(control_pb2.NodeMessage(calibration=calibration_pb2.CalibrationReport(
        node_id="phone-1",
        session_id=coordinator.session_id,
        stream_epoch=3,
        cameras=[calibration_pb2.CameraCalibration(
            stream_id=VIDEO_ULTRAWIDE,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=494.3, fy=494.0, cx=640.0, cy=360.0, width=1280, height=720,
            ),
            parent_stream_id=VIDEO_WIDE,
            parent_from_camera=transform,
            calibration_id=7,
        )],
    )))
    await asyncio.sleep(0.01)

    health = coordinator.health
    calibration = health.calibrations[VIDEO_ULTRAWIDE]
    assert (calibration.fx, calibration.fy, calibration.cx, calibration.cy) == pytest.approx((494.3, 494.0, 640.0, 360.0))
    assert (calibration.width, calibration.height) == (1280, 720)
    assert calibration.parent_stream_id == VIDEO_WIDE
    assert calibration.parent_from_camera == pytest.approx(transform)
    assert calibration.calibration_id == 7
    assert calibration.session_id == coordinator.session_id
    assert calibration.stream_epoch == 3
    assert len(events) == 1
    event: CalibrationEvent = events[0]
    assert event.node_id == "phone-1"
    assert event.session_id == coordinator.session_id
    assert event.stream_epoch == 3
    assert event.stream_id == VIDEO_ULTRAWIDE
    assert event.intrinsics_fx_fy_cx_cy == pytest.approx((494.3, 494.0, 640.0, 360.0))
    assert event.resolution_wh == (1280, 720)
    assert event.parent_stream_id == VIDEO_WIDE
    assert event.parent_from_camera == pytest.approx(transform)
    assert event.calibration_id == 7
    await call.write(control_pb2.NodeMessage(status=control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        stream_epoch=4,
    )))
    await asyncio.sleep(0.01)
    assert coordinator.health.calibrations == {}
    await call.write(control_pb2.NodeMessage(calibration=calibration_pb2.CalibrationReport(
        node_id="phone-1",
        session_id=coordinator.session_id,
        stream_epoch=3,
        cameras=[calibration_pb2.CameraCalibration(stream_id=VIDEO_ULTRAWIDE)],
    )))
    await asyncio.sleep(0.01)
    assert coordinator.health.calibrations == {}
    await call.done_writing()


@pytest.mark.anyio
async def test_dual_lidar_calibration_entry_reaches_health_and_sink(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A supported dual LiDAR calibration uses the existing report pipeline."""
    events: list[CalibrationEvent] = []
    coordinator._on_calibration = events.append
    call: Any = coordinator_stub.Control()
    await call.write(control_pb2.NodeMessage(hello=control_pb2.NodeHello(
        protocol_version=control_pb2.PROTOCOL_VERSION_5,
        node_id="phone-1",
        camera="rear-dual",
        capabilities=capability_pb2.NodeCapabilities(streams=[
            capability_pb2.StreamCapability(stream_id=DEPTH_LIDAR, supported=True),
        ]),
    )))
    assert (await call.read()).WhichOneof("msg") == "welcome"
    assert (await call.read()).WhichOneof("msg") == "command"
    await call.write(control_pb2.NodeMessage(calibration=calibration_pb2.CalibrationReport(
        node_id="phone-1",
        session_id=coordinator.session_id,
        stream_epoch=1,
        cameras=[calibration_pb2.CameraCalibration(
            stream_id=DEPTH_LIDAR,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=1000.0,
                fy=900.0,
                cx=731.25,
                cy=411.5,
                width=1600,
                height=1200,
            ),
            calibration_id=3,
        )],
    )))
    await asyncio.sleep(0.01)

    calibration = coordinator.health.calibrations[DEPTH_LIDAR]
    assert (calibration.width, calibration.height) == (1600, 1200)
    assert [event.stream_id for event in events] == [DEPTH_LIDAR]
    await call.done_writing()


@pytest.mark.anyio
async def test_calibration_ahead_of_first_status_is_accepted(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """The report rides the control stream right after the start ack, so it
    can beat the first status/sample that teaches health the new epoch."""
    events: list[CalibrationEvent] = []
    coordinator._on_calibration = events.append
    call: Any = coordinator_stub.Control()
    await call.write(control_pb2.NodeMessage(hello=control_pb2.NodeHello(
        protocol_version=control_pb2.PROTOCOL_VERSION_5,
        node_id="phone-1",
        camera="rear-dual",
        capabilities=capability_pb2.NodeCapabilities(streams=[
            capability_pb2.StreamCapability(stream_id=VIDEO_WIDE, supported=True),
        ]),
    )))
    assert (await call.read()).WhichOneof("msg") == "welcome"
    assert (await call.read()).WhichOneof("msg") == "command"
    # No status yet: health still holds the hello-reset epoch 0.
    await call.write(control_pb2.NodeMessage(calibration=calibration_pb2.CalibrationReport(
        node_id="phone-1",
        session_id=coordinator.session_id,
        stream_epoch=17,
        cameras=[calibration_pb2.CameraCalibration(
            stream_id=VIDEO_WIDE,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=855.0, fy=855.0, cx=640.0, cy=360.0, width=1280, height=720,
            ),
        )],
    )))
    await asyncio.sleep(0.01)

    assert len(events) == 1
    assert coordinator.health.calibrations[VIDEO_WIDE].stream_epoch == 17
    await call.write(control_pb2.NodeMessage(status=control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        stream_epoch=17,
    )))
    await asyncio.sleep(0.01)
    assert coordinator.health.calibrations[VIDEO_WIDE].stream_epoch == 17
    await call.done_writing()


@pytest.mark.anyio
async def test_calibration_ahead_of_first_video_sample_is_retained(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """The first matching video sample promotes, rather than erases, calibration."""
    call: Any = coordinator_stub.Control()
    await call.write(control_pb2.NodeMessage(hello=control_pb2.NodeHello(
        protocol_version=control_pb2.PROTOCOL_VERSION_5,
        node_id="phone-1",
        camera="rear-dual",
        capabilities=capability_pb2.NodeCapabilities(streams=[
            capability_pb2.StreamCapability(stream_id=VIDEO_WIDE, supported=True),
        ]),
    )))
    assert (await call.read()).WhichOneof("msg") == "welcome"
    assert (await call.read()).WhichOneof("msg") == "command"
    await call.write(control_pb2.NodeMessage(calibration=calibration_pb2.CalibrationReport(
        node_id="phone-1",
        session_id=coordinator.session_id,
        stream_epoch=17,
        cameras=[calibration_pb2.CameraCalibration(
            stream_id=VIDEO_WIDE,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=855.0, fy=855.0, cx=640.0, cy=360.0, width=1280, height=720,
            ),
        )],
    )))
    await asyncio.sleep(0.01)

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(
            coordinator.session_id,
            epoch=17,
            stream_id=VIDEO_WIDE,
        )

    summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())

    assert summary.received_count == 1
    assert coordinator.health.calibrations[VIDEO_WIDE].stream_epoch == 17
    await call.done_writing()


@pytest.mark.anyio
async def test_recording_status_transition_persists_unique_observation_sidecars(
    coordinator: CoordinatorServer,
) -> None:
    """Stopping or replacing a recording durably snapshots its live identities."""
    first_identity = ObservedIdentity("phone-1", VIDEO_ULTRAWIDE, 1, 1, 1, 10)
    second_identity = ObservedIdentity("phone-1", VIDEO_ULTRAWIDE, 2, 1, 1, 20)
    coordinator._apply_status(control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        recording=control_pb2.RecordingState(recording_id="recording-a", active=True),
    ))
    coordinator._admission.replace_observations("recording-a", {first_identity})

    coordinator._apply_status(control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_READY,
        recording=control_pb2.RecordingState(recording_id="recording-a", active=False),
    ))
    coordinator._apply_status(control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        recording=control_pb2.RecordingState(recording_id="recording-b", active=True),
    ))
    coordinator._admission.replace_observations("recording-b", {second_identity})
    coordinator._apply_status(control_pb2.NodeStatus(
        state=control_pb2.NODE_STATE_STREAMING,
        recording=control_pb2.RecordingState(recording_id="recording-c", active=True),
    ))
    coordinator._persist_live_observations("recording-a")

    first = read_live_observations(
        coordinator._observation_root / f"{coordinator.session_id}-recording-a.json"
    )
    second = read_live_observations(
        coordinator._observation_root / f"{coordinator.session_id}-recording-b.json"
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
                    protocol_version=control_pb2.PROTOCOL_VERSION_5,
                    node_id=node_id,
                )
            )
        )
        welcome: control_pb2.CoordinatorMessage = await call.read()
        command: control_pb2.CoordinatorMessage = await call.read()
        assert welcome.WhichOneof("msg") == "welcome"
        assert command.command.type == control_pb2.COMMAND_TYPE_START
        return command.command

    first_call: Any = stubs[0].Control()
    second_call: Any = stubs[1].Control()
    try:
        first_command: control_pb2.Command = await hello(first_call, "old-phone")
        second_command: control_pb2.Command = await hello(second_call, "new-phone")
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

        health = coordinator.health
        assert health.node_id == "new-phone"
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
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
                node_id=node_id,
            )
        )
        await requests_finished.wait()

    first_responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages("old-phone"),
        PeerContext("peer-old"),
    )
    second_responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages("new-phone"),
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
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
                node_id="phone-1",
            )
        )
    )
    await call.read()
    command_message: control_pb2.CoordinatorMessage = await call.read()
    command_id: str = command_message.command.command_id
    assert any(command_id in pending for pending in coordinator._pending_commands.values())

    await call.done_writing()
    assert await call.read() is grpc.aio.EOF
    assert all(command_id not in pending for pending in coordinator._pending_commands.values())


@pytest.mark.anyio
async def test_protocol_version_mismatch_aborts_with_both_versions(
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A mismatched hello fails clearly instead of negotiating."""

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(protocol_version=99, node_id="phone-1")
        )

    call = coordinator_stub.Control(messages())
    with pytest.raises(grpc.aio.AioRpcError) as raised:
        await call.read()
    assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "99" in raised.value.details()
    assert str(control_pb2.PROTOCOL_VERSION_5) in raised.value.details()


@pytest.mark.anyio
async def test_video_ingest_emits_domain_events_summary_and_health(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Accepted protobuf samples cross the boundary as domain events."""
    events: list[VideoSampleEvent] = []
    coordinator._on_sample = events.append

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id, sequence=1, keyframe=True)
        yield video_sample(coordinator.session_id, sequence=3)

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    health = coordinator.health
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
    coordinator._on_pose = events.append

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
    health = coordinator.health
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


@pytest.mark.anyio
async def test_dual_motion_pose_is_admitted_without_intrinsics(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Dual mode admits its advertised orientation-only CoreMotion stream."""
    events: list[PoseSampleEvent] = []
    coordinator._on_pose = events.append

    async def samples() -> AsyncIterator[pose_pb2.PoseSample]:
        sample: pose_pb2.PoseSample = pose_sample(
            coordinator.session_id,
            stream_id=POSE_MOTION,
        )
        sample.ClearField("intrinsics")
        yield sample

    async with live_control(
        coordinator_stub,
        camera="rear-dual",
        video_stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
        extra_stream_ids=(POSE_MOTION,),
    ):
        summary: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(samples())

    assert summary.received_count == 1
    assert isinstance(events[0], MotionAttitudeEvent)
    assert events[0].stream_id == POSE_MOTION


@pytest.mark.anyio
@pytest.mark.parametrize(
    "invalid_case",
    [
        "motion_translation",
        "motion_zero_quaternion",
        "motion_nonfinite_quaternion",
        "motion_intrinsics",
        "arkit_missing_intrinsics",
        "arkit_invalid_intrinsics",
        "arkit_invalid_resolution",
    ],
)
async def test_pose_validation_rejects_before_identity_state_is_committed(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
    invalid_case: str,
) -> None:
    """Malformed per-stream pose measurements abort without consuming sequence."""
    is_motion: bool = invalid_case.startswith("motion_")
    stream_id: str = POSE_MOTION if is_motion else POSE_ARKIT
    camera: str = "rear-dual" if is_motion else "arkit-rgb"
    sample: pose_pb2.PoseSample = pose_sample(coordinator.session_id, stream_id=stream_id)
    if is_motion:
        sample.ClearField("intrinsics")
    if invalid_case == "motion_translation":
        sample.pose.translation_x = 1.0
    elif invalid_case == "motion_zero_quaternion":
        sample.pose.ClearField("quaternion_y")
        sample.pose.ClearField("quaternion_w")
    elif invalid_case == "motion_nonfinite_quaternion":
        sample.pose.quaternion_x = math.nan
    elif invalid_case == "motion_intrinsics":
        sample.intrinsics.CopyFrom(pose_pb2.CameraIntrinsics(fx=1.0, fy=1.0, width=1, height=1))
    elif invalid_case == "arkit_missing_intrinsics":
        sample.ClearField("intrinsics")
    elif invalid_case == "arkit_invalid_intrinsics":
        sample.intrinsics.fx = math.inf
    elif invalid_case == "arkit_invalid_resolution":
        sample.intrinsics.width = 0

    async def samples() -> AsyncIterator[pose_pb2.PoseSample]:
        yield sample

    extra_stream_ids: tuple[str, ...] = (POSE_MOTION,) if is_motion else ()
    async with live_control(
        coordinator_stub,
        camera=camera,
        video_stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE) if is_motion else (VIDEO_WIDE,),
        extra_stream_ids=extra_stream_ids,
    ):
        with pytest.raises(grpc.aio.AioRpcError) as raised:
            await coordinator_stub.StreamPoses(samples())
        assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT

        healthy: pose_pb2.PoseSample = pose_sample(coordinator.session_id, stream_id=stream_id)
        if is_motion:
            healthy.ClearField("intrinsics")

        async def healthy_samples() -> AsyncIterator[pose_pb2.PoseSample]:
            yield healthy

        summary: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(healthy_samples())
    assert summary.received_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("camera", "stream_id", "extra_stream_ids"),
    [
        ("rear-dual", POSE_ARKIT, ()),
        ("arkit-rgb", POSE_MOTION, (POSE_MOTION,)),
    ],
)
async def test_pose_admission_rejects_camera_stream_mismatches(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
    camera: str,
    stream_id: str,
    extra_stream_ids: tuple[str, ...],
) -> None:
    """Advertised pose IDs cannot cross the exact capture-mode boundary."""
    events: list[PoseSampleEvent] = []
    coordinator._on_pose = events.append

    async def samples() -> AsyncIterator[pose_pb2.PoseSample]:
        sample: pose_pb2.PoseSample = pose_sample(coordinator.session_id, stream_id=stream_id)
        if stream_id == POSE_MOTION:
            sample.ClearField("intrinsics")
        yield sample

    async with live_control(
        coordinator_stub,
        camera=camera,
        extra_stream_ids=extra_stream_ids,
    ):
        summary: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(samples())

    assert summary.received_count == 0
    assert events == []


@pytest.mark.anyio
async def test_old_session_is_counted_as_drop_but_not_accepted(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A delayed sample from a dead coordinator session is nonfatal."""
    events: list[VideoSampleEvent] = []
    coordinator._on_sample = events.append

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample("old-session")

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    assert summary.received_count == 0
    assert events == []
    assert coordinator.health.observed_drops == 1


@pytest.mark.anyio
async def test_video_acceptance_follows_advertised_stream_id(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """An ARKit-mode hello (video/wide) accepts wide and drops other video ids."""

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id, sequence=1, stream_id=VIDEO_WIDE)
        yield video_sample(coordinator.session_id, sequence=2, stream_id=VIDEO_ULTRAWIDE)

    async with live_control(coordinator_stub, video_stream_id=VIDEO_WIDE):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    assert summary.received_count == 1
    assert coordinator.health.observed_drops == 1


@pytest.mark.anyio
async def test_dual_video_acceptance_allows_every_advertised_supported_stream(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A dual hello accepts both cameras and drops an unadvertised third id."""

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id, sequence=1, stream_id=VIDEO_WIDE)
        yield video_sample(coordinator.session_id, sequence=1, stream_id=VIDEO_ULTRAWIDE)
        yield video_sample(coordinator.session_id, sequence=1, stream_id="video/telephoto")

    async with live_control(
        coordinator_stub,
        video_stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
    ):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())

    assert summary.received_count == 2
    assert coordinator.health.streams[VIDEO_WIDE].sample_count == 1
    assert coordinator.health.streams[VIDEO_ULTRAWIDE].sample_count == 1
    assert coordinator.health.observed_drops == 1


@pytest.mark.anyio
async def test_epoch_regression_within_video_rpc_is_rejected(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A single transport connection cannot move backward to an old epoch."""

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id, epoch=2)
        yield video_sample(coordinator.session_id, epoch=1)

    async with live_control(coordinator_stub):
        with pytest.raises(grpc.aio.AioRpcError) as raised:
            await coordinator_stub.StreamVideo(samples())
    assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "epoch regressed" in raised.value.details()


@pytest.mark.anyio
async def test_epoch_regression_across_video_rpcs_is_rejected(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A later RPC cannot return a stream to an older epoch."""

    async def epoch_samples(epoch: int) -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id, epoch=epoch)

    async with live_control(coordinator_stub):
        first_summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(
            epoch_samples(2)
        )
        assert first_summary.received_count == 1
        with pytest.raises(grpc.aio.AioRpcError) as raised:
            await coordinator_stub.StreamVideo(epoch_samples(1))
    assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "epoch regressed" in raised.value.details()


@pytest.mark.anyio
async def test_epoch_regression_precedes_stale_timestamp_filter(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """An older timestamp cannot hide a protocol-invalid epoch regression."""

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(
            coordinator.session_id, epoch=17, source_timestamp_ns=200
        )
        yield video_sample(
            coordinator.session_id, epoch=16, source_timestamp_ns=100
        )

    async with live_control(coordinator_stub):
        with pytest.raises(grpc.aio.AioRpcError) as raised:
            await coordinator_stub.StreamVideo(samples())
    assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "epoch regressed" in raised.value.details()


@pytest.mark.anyio
async def test_new_epoch_cannot_replay_an_older_source_timestamp(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """An epoch advance cannot relabel a stale capture as a fresh sample."""
    events: list[VideoSampleEvent] = []
    coordinator._on_sample = events.append

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(
            coordinator.session_id, epoch=1, sequence=1, source_timestamp_ns=200
        )
        yield video_sample(
            coordinator.session_id, epoch=2, sequence=1, source_timestamp_ns=100
        )
        yield video_sample(
            coordinator.session_id, epoch=2, sequence=1, source_timestamp_ns=300
        )

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(
            samples()
        )

    assert summary.received_count == 2
    assert [event.source_timestamp_ns for event in events] == [200, 300]
    assert coordinator.health.observed_drops == 1


@pytest.mark.anyio
async def test_reboot_timestamp_reset_is_accepted_after_new_hello(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A node reboot restarts mach_absolute near zero; a fresh hello must
    reset the source-timestamp high-water or every post-reboot sample would
    be dropped as a regression."""
    events: list[VideoSampleEvent] = []
    coordinator._on_sample = events.append

    async def one_sample(epoch: int, timestamp_ns: int) -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(
            coordinator.session_id, epoch=epoch, sequence=1, source_timestamp_ns=timestamp_ns
        )

    async with live_control(coordinator_stub):
        before: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(
            one_sample(epoch=1, timestamp_ns=5_000_000_000_000)
        )
    async with live_control(coordinator_stub):
        after: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(
            one_sample(epoch=2, timestamp_ns=1_000_000)
        )

    assert before.received_count == 1
    assert after.received_count == 1
    assert [event.source_timestamp_ns for event in events] == [5_000_000_000_000, 1_000_000]


@pytest.mark.anyio
async def test_epoch_and_sequence_state_persists_across_pose_rpcs(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Pose reconnects cannot replay sequences or regress their epoch."""
    events: list[PoseSampleEvent] = []
    coordinator._on_pose = events.append

    async def one_sample(epoch: int, sequence: int) -> AsyncIterator[pose_pb2.PoseSample]:
        yield pose_sample(coordinator.session_id, epoch=epoch, sequence=sequence)

    async with live_control(coordinator_stub, camera="arkit-rgb", video_stream_id=VIDEO_WIDE):
        first: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(
            one_sample(epoch=2, sequence=2)
        )
        duplicate: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(
            one_sample(epoch=2, sequence=2)
        )
        with pytest.raises(grpc.aio.AioRpcError) as raised:
            await coordinator_stub.StreamPoses(one_sample(epoch=1, sequence=3))

    assert first.received_count == 1
    assert duplicate.received_count == 0
    assert [event.sequence for event in events] == [2]
    assert raised.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert coordinator.health.streams[POSE_ARKIT].observed_drops == 2


@pytest.mark.anyio
async def test_zero_and_duplicate_sequences_are_dropped_and_counted(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Invalid and non-advancing sequence numbers never reach consumers."""
    events: list[VideoSampleEvent] = []
    coordinator._on_sample = events.append

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        for sequence in (0, 1, 1, 2):
            yield video_sample(coordinator.session_id, sequence=sequence)

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    assert summary.received_count == 2
    assert [event.sequence for event in events] == [1, 2]
    assert coordinator.health.observed_drops == 2


@pytest.mark.anyio
async def test_capture_ids_must_be_nonzero_and_increase_per_stream_epoch(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Invalid capture ids are dropped and counted like bad sequences."""
    videos: list[VideoSampleEvent] = []
    poses: list[PoseSampleEvent] = []
    coordinator._on_sample = videos.append
    coordinator._on_pose = poses.append

    async def video_samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id, sequence=1, capture_id=0, stream_id=VIDEO_WIDE)
        yield video_sample(coordinator.session_id, sequence=2, capture_id=5, stream_id=VIDEO_WIDE)
        yield video_sample(coordinator.session_id, sequence=3, capture_id=5, stream_id=VIDEO_WIDE)

    async def pose_samples() -> AsyncIterator[pose_pb2.PoseSample]:
        yield pose_sample(coordinator.session_id, sequence=1, capture_id=7)
        yield pose_sample(coordinator.session_id, sequence=2, capture_id=6)

    async with live_control(
        coordinator_stub,
        camera="arkit-rgb",
        video_stream_id=VIDEO_WIDE,
    ):
        video_summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(
            video_samples()
        )
        pose_summary: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(
            pose_samples()
        )

    assert video_summary.received_count == 1
    assert pose_summary.received_count == 1
    assert [event.capture_id for event in videos] == [5]
    assert [event.capture_id for event in poses] == [7]
    assert coordinator.health.observed_drops == 3


def test_association_accounting_reaches_node_health() -> None:
    """Verification counters are visible without controlling sample logging."""
    coordinator: CoordinatorServer = CoordinatorServer()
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

    health = coordinator.health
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

    coordinator._on_sample = consume

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        for sequence in range(1, 51):
            yield video_sample(coordinator.session_id, sequence=sequence)

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    assert summary.received_count == 50
    assert sequences == list(range(1, 51))
    assert maximum_active_callbacks == 1


@pytest.mark.anyio
async def test_v3_multimodal_streams_use_shared_identity_admission(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """IMU, depth, and confidence reject replayed identities like video and pose."""
    imu_events: list[ImuSampleEvent] = []
    depth_events: list[DepthSampleEvent] = []
    confidence_events: list[ConfidenceSampleEvent] = []
    coordinator._on_imu = imu_events.append
    coordinator._on_depth = depth_events.append
    coordinator._on_confidence = confidence_events.append

    async def imu_samples() -> AsyncIterator[imu_pb2.ImuSample]:
        for sequence in (1, 1, 3):
            yield imu_pb2.ImuSample(
                identity=sample_identity(coordinator.session_id, IMU_MOTION, sequence),
                accel_x=1.0,
                gyro_z=2.0,
            )

    async def depth_samples() -> AsyncIterator[depth_pb2.DepthSample]:
        yield depth_pb2.DepthSample(
            identity=sample_identity(coordinator.session_id, DEPTH_ARKIT, capture_id=7),
            width=2,
            height=1,
            row_stride_bytes=4,
            encoding=depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE,
            unit_scale=0.001,
            data=b"\xe8\x03\x00\x00",
        )

    async def confidence_samples() -> AsyncIterator[depth_pb2.ConfidenceSample]:
        yield depth_pb2.ConfidenceSample(
            identity=sample_identity(coordinator.session_id, CONFIDENCE_ARKIT, capture_id=7),
            width=2,
            height=1,
            row_stride_bytes=2,
            data=b"\x02\x00",
        )

    async with live_control(coordinator_stub, camera="arkit-rgb"):
        imu_summary: imu_pb2.ImuStreamSummary = await coordinator_stub.StreamImu(imu_samples())
        depth_summary: depth_pb2.DepthStreamSummary = await coordinator_stub.StreamDepth(depth_samples())
        confidence_summary: depth_pb2.ConfidenceStreamSummary = await coordinator_stub.StreamConfidence(confidence_samples())

    assert imu_summary.received_count == 2
    assert depth_summary.received_count == 1
    assert confidence_summary.received_count == 1
    assert [event.sequence for event in imu_events] == [1, 3]
    assert depth_events[0].capture_id == confidence_events[0].capture_id == 7
    assert coordinator.health.streams[IMU_MOTION].observed_drops == 2


@pytest.mark.anyio
async def test_dual_lidar_depth_is_admitted_only_for_rear_dual_capability(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Advertised AVFoundation LiDAR depth is valid only in dual mode."""
    depth_events: list[DepthSampleEvent] = []
    coordinator._on_depth = depth_events.append

    async def depth_samples() -> AsyncIterator[depth_pb2.DepthSample]:
        yield depth_pb2.DepthSample(
            identity=sample_identity(coordinator.session_id, DEPTH_LIDAR),
            width=2, height=1, row_stride_bytes=4,
            encoding=depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE,
            unit_scale=0.001, data=b"\xe8\x03\x00\x00",
        )

    async with live_control(
        coordinator_stub,
        video_stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
        camera="rear-dual",
        extra_stream_ids=(DEPTH_LIDAR,),
    ):
        summary: depth_pb2.DepthStreamSummary = await coordinator_stub.StreamDepth(
            depth_samples()
        )

    assert summary.received_count == 1
    assert [event.stream_id for event in depth_events] == [DEPTH_LIDAR]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("camera", "stream_id", "extra_stream_ids"),
    [
        ("rear-dual", DEPTH_ARKIT, ()),
        ("arkit-rgb", DEPTH_LIDAR, (DEPTH_LIDAR,)),
    ],
)
async def test_depth_admission_rejects_camera_stream_mismatches(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
    camera: str,
    stream_id: str,
    extra_stream_ids: tuple[str, ...],
) -> None:
    """Supported depth IDs cannot cross the exact capture-mode boundary."""
    depth_events: list[DepthSampleEvent] = []
    coordinator._on_depth = depth_events.append

    async def depth_samples() -> AsyncIterator[depth_pb2.DepthSample]:
        yield depth_pb2.DepthSample(
            identity=sample_identity(coordinator.session_id, stream_id),
            width=2,
            height=1,
            row_stride_bytes=4,
            encoding=depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE,
            unit_scale=0.001,
            data=b"\xe8\x03\x00\x00",
        )

    async with live_control(
        coordinator_stub,
        camera=camera,
        extra_stream_ids=extra_stream_ids,
    ):
        summary: depth_pb2.DepthStreamSummary = await coordinator_stub.StreamDepth(
            depth_samples()
        )

    assert summary.received_count == 0
    assert depth_events == []


@pytest.mark.anyio
async def test_known_camera_modes_enforce_video_and_confidence_contracts(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Advertised capabilities cannot bypass known-mode exact stream sets."""
    async def confidence_samples() -> AsyncIterator[depth_pb2.ConfidenceSample]:
        yield depth_pb2.ConfidenceSample(
            identity=sample_identity(coordinator.session_id, CONFIDENCE_ARKIT),
            width=1, height=1, row_stride_bytes=1, data=b"\x01",
        )

    async with live_control(
        coordinator_stub,
        camera="rear-dual",
        video_stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
    ):
        confidence: depth_pb2.ConfidenceStreamSummary = await coordinator_stub.StreamConfidence(
            confidence_samples()
        )
    assert confidence.received_count == 0

    async def ultrawide_samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample(coordinator.session_id, stream_id=VIDEO_ULTRAWIDE)

    async with live_control(
        coordinator_stub,
        camera="arkit-rgb",
        video_stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
    ):
        video: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(ultrawide_samples())
    assert video.received_count == 0


@pytest.mark.anyio
async def test_unknown_camera_fallback_allows_only_advertised_video_and_imu(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Legacy camera strings cannot self-advertise pose or depth admission."""
    async def pose_samples() -> AsyncIterator[pose_pb2.PoseSample]:
        yield pose_sample(coordinator.session_id)

    async def depth_samples() -> AsyncIterator[depth_pb2.DepthSample]:
        yield depth_pb2.DepthSample(
            identity=sample_identity(coordinator.session_id, DEPTH_ARKIT),
            width=1, height=1, row_stride_bytes=2,
            encoding=depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE,
            unit_scale=0.001, data=b"\x01\x00",
        )

    async with live_control(coordinator_stub, camera="rear-ultra-wide"):
        pose: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(pose_samples())
        depth: depth_pb2.DepthStreamSummary = await coordinator_stub.StreamDepth(depth_samples())
    assert pose.received_count == 0
    assert depth.received_count == 0


@pytest.mark.anyio
async def test_rpc_type_and_active_node_are_bound_before_capability_admission(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Claimed advertised IDs cannot cross RPC types or active node identity."""
    depth_events: list[DepthSampleEvent] = []
    video_events: list[VideoSampleEvent] = []
    coordinator._on_depth = depth_events.append
    coordinator._on_sample = video_events.append

    async def wrong_depth_stream() -> AsyncIterator[depth_pb2.DepthSample]:
        yield depth_pb2.DepthSample(
            identity=sample_identity(coordinator.session_id, VIDEO_ULTRAWIDE),
            width=1,
            height=1,
            row_stride_bytes=2,
            encoding=depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE,
            unit_scale=0.001,
            data=b"\x01\x00",
        )

    async def wrong_video_node() -> AsyncIterator[video_pb2.VideoSample]:
        sample: video_pb2.VideoSample = video_sample(coordinator.session_id)
        sample.identity.node_id = "different-phone"
        yield sample

    async with live_control(coordinator_stub):
        depth_summary = await coordinator_stub.StreamDepth(wrong_depth_stream())
        video_summary = await coordinator_stub.StreamVideo(wrong_video_node())

    assert depth_summary.received_count == 0
    assert video_summary.received_count == 0
    assert depth_events == []
    assert video_events == []
    assert coordinator.health.observed_drops == 2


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
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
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
    assert configure_message.configure.command_id == command_id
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
    assert coordinator.health.applied_configuration == {}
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
    health = coordinator.health
    assert health.capabilities[DEPTH_ARKIT].supported is False
    assert health.applied_configuration[DEPTH_ARKIT].enabled is False
    assert health.applied_configuration[VIDEO_ULTRAWIDE].enabled is True
    call.cancel()


@pytest.mark.anyio
async def test_new_hello_clears_connection_owned_applied_state_and_telemetry() -> None:
    """A reconnect exposes no applied or reported state from the old node."""
    coordinator: CoordinatorServer = CoordinatorServer(auto_start=False)
    coordinator._health.applied_configuration = {
        DEPTH_ARKIT: AppliedStreamStatus(
            enabled=True,
            supported=True,
            detail="",
        )
    }
    coordinator._health.streams[DEPTH_ARKIT] = StreamHealth(sample_count=3)

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_5,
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
    health = coordinator.health
    assert health.node_id == "new-phone"
    assert health.applied_configuration == {}
    assert health.streams == {}
    await responses.aclose()
