"""Capture-start and preparation behavior for the coordinator server."""

import asyncio
import math
import threading
import time
from collections.abc import AsyncIterator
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
from support import (
    PeerContext,
    calibration_report,
    live_control,
    pose_sample,
    sample_identity,
    video_sample,
)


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
