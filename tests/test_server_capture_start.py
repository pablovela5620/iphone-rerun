"""Capture-start and preparation behavior for the coordinator server."""

import asyncio
import json
import math
import threading
import time
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import grpc
import pytest

from iphone_rerun.association import FrameAssociator
from iphone_rerun.node_health import NodeHealth, StreamHealth
from iphone_rerun.node_registry import NodeConnection
from iphone_rerun.observations import ObservedIdentity, read_live_observations
from iphone_rerun.server import CoordinatorServer
from iphone_rerun.time_sync_session import TimeSyncSession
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


def _install_connection(
    coordinator: CoordinatorServer,
    queue: asyncio.Queue[control_pb2.CoordinatorMessage] | None = None,
) -> NodeConnection:
    """Install one direct-test connection and its camera metadata."""
    connection: NodeConnection = NodeConnection(
        token="connection",
        queue=queue or asyncio.Queue(),
        peer="peer",
        hello=control_pb2.NodeHello(node_id="phone-1", camera="rear-dual"),
        generation=1,
    )
    coordinator.register_node(connection)
    return connection


@pytest.mark.anyio
async def test_control_handshake_returns_process_session_and_auto_start(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A valid hello receives Welcome followed by the automatic START."""

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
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
    while command_message.WhichOneof("msg") == "configure":
        # Skip the welcome-time depth auto-enable configure.
        command_message = await call.read()

    assert welcome_message.welcome.session_id == coordinator.session_id
    assert welcome_message.welcome.protocol_version == control_pb2.PROTOCOL_VERSION_6
    assert command_message.command.type == control_pb2.COMMAND_TYPE_START
    assert command_message.command.command_id
    assert coordinator.health.nodes["phone-1"].node_id == "phone-1"
    assert coordinator.camera_for("phone-1") == "rear"
    assert coordinator.health.nodes["phone-1"].recording.recording_id == "recording-1"
    assert coordinator.health.nodes["phone-1"].recording.active is True
    assert coordinator.health.nodes["phone-1"].recording.segment_index == 7


@pytest.mark.anyio
async def test_control_handshake_does_not_start_capture_by_default() -> None:
    """A valid hello stays connected until capture is explicitly started."""
    coordinator: CoordinatorServer = CoordinatorServer()
    requests_finished: asyncio.Event = asyncio.Event()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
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
        response: control_pb2.CoordinatorMessage = await anext(responses)
        while response.WhichOneof("msg") == "configure":
            # Skip the welcome-time depth auto-enable configure.
            response = await anext(responses)
        assert response.WhichOneof("msg") == "time_ping"
        assert coordinator.health.nodes["phone-1"].state != "streaming"
        assert coordinator.health.capture.active is False
    finally:
        requests_finished.set()
        await responses.aclose()


@pytest.mark.anyio
async def test_control_cleanup_keeps_roster_but_removes_connection_stats() -> None:
    """Waiting is pre-first-node only; disconnect cleanup is symmetric."""
    coordinator: CoordinatorServer = CoordinatorServer()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
                node_id="phone-1",
            )
        )

    assert coordinator.health.state == "waiting"
    responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages(), PeerContext("peer-cleanup")
    )
    assert (await anext(responses)).WhichOneof("msg") == "welcome"
    await responses.aclose()

    assert coordinator.health.state == "idle"
    assert coordinator.health.nodes["phone-1"].state == "disconnected"
    assert coordinator.node_registry.stats("phone-1") is None


@pytest.mark.anyio
async def test_sync_history_survives_disconnect_before_capture_report(
    tmp_path: Path,
) -> None:
    """Capture-scoped mappings outlive connection-generation cleanup."""
    coordinator: CoordinatorServer = CoordinatorServer(transfer_root=tmp_path)
    connection: NodeConnection = NodeConnection(
        token="connection",
        queue=asyncio.Queue(),
        peer="peer",
        hello=control_pb2.NodeHello(
            node_id="phone-1",
            camera="rear-dual",
            recording=control_pb2.RecordingState(
                recording_id="recording-1",
                active=True,
            ),
        ),
        generation=1,
    )
    coordinator.register_node(connection)
    await coordinator.start_capture()
    assert isinstance(connection.time_sync, TimeSyncSession)
    ping_id: str = connection.time_sync.send_ping(advance_refresh=True)
    pending: tuple[int, int] | None = connection.time_sync.pending_send(ping_id)
    assert pending is not None
    _refresh_id, coordinator_send_ns = pending
    connection.time_sync.handle_pong(
        control_pb2.TimePong(
            ping_id=ping_id,
            coordinator_send_ns=coordinator_send_ns,
            node_receive_ns=coordinator_send_ns + 50,
            node_send_ns=coordinator_send_ns + 50,
        ),
        coordinator_receive_ns=coordinator_send_ns + 100,
    )
    assert coordinator.node_registry.supersede("phone-1", connection) == "recording-1"

    await coordinator.stop_capture()

    report_path: Path = (
        tmp_path / "accepted" / "recording-1" / "sync_report.json"
    )
    payload: dict[str, Any] = json.loads(report_path.read_text())
    history: list[dict[str, Any]] = payload["nodes"]["phone-1"]["history"]
    assert len(history) == 1
    assert history[0]["coordinator_ns"] == coordinator_send_ns + 50


@pytest.mark.anyio
async def test_welcome_adopts_active_recording_after_coordinator_restart() -> None:
    """A fresh session reattaches to recording work that it did not stop."""
    coordinator: CoordinatorServer = CoordinatorServer()
    requests_finished: asyncio.Event = asyncio.Event()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
                node_id="phone-1",
                recording=control_pb2.RecordingState(
                    recording_id="surviving-recording",
                    active=True,
                ),
            )
        )
        await requests_finished.wait()

    responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages(), PeerContext("peer-restart-adopt")
    )
    try:
        assert (await anext(responses)).WhichOneof("msg") == "welcome"
        command: control_pb2.CoordinatorMessage = await anext(responses)
        assert command.command.type == control_pb2.COMMAND_TYPE_START
        assert command.command.command_id == coordinator.health.capture.capture_id
        assert coordinator.health.capture.active
    finally:
        requests_finished.set()
        await responses.aclose()


@pytest.mark.anyio
async def test_welcome_replays_stop_for_recording_stopped_in_current_session() -> None:
    """A superseding welcome still receives a STOP lost by its predecessor."""
    coordinator: CoordinatorServer = CoordinatorServer()
    original: NodeConnection = NodeConnection(
        token="original",
        queue=asyncio.Queue(),
        peer="original-peer",
        hello=control_pb2.NodeHello(
            node_id="phone-1",
            recording=control_pb2.RecordingState(
                recording_id="session-recording",
                active=True,
            ),
        ),
        generation=1,
    )
    coordinator.register_node(original)
    await coordinator.start_capture()
    original.queue.get_nowait()
    stop_id: str = await coordinator.stop_capture()
    original.queue.get_nowait()
    requests_finished: asyncio.Event = asyncio.Event()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
                node_id="phone-1",
                recording=control_pb2.RecordingState(
                    recording_id="session-recording",
                    active=True,
                ),
            )
        )
        await requests_finished.wait()

    responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages(), PeerContext("peer-superseding-stop")
    )
    try:
        assert (await anext(responses)).WhichOneof("msg") == "welcome"
        command: control_pb2.CoordinatorMessage = await anext(responses)
        assert command.command.type == control_pb2.COMMAND_TYPE_STOP
        assert command.command.command_id == stop_id
        assert not coordinator.health.capture.active
    finally:
        requests_finished.set()
        await responses.aclose()


@pytest.mark.anyio
async def test_start_capture_callback_runs_once_for_an_idempotent_capture() -> None:
    """Repeated START reuses one capture id and one prepared viewer boundary."""
    capture_starts: list[Sequence[CameraMode | str]] = []
    def prepare_capture(cameras: Sequence[CameraMode | str]) -> bool:
        capture_starts.append(cameras)
        return True

    coordinator: CoordinatorServer = CoordinatorServer(on_capture_start=prepare_capture)
    requests_finished: asyncio.Event = asyncio.Event()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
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
        first_capture_id: str = ""
        for expected_count in (1, 1):
            command_id: str = await coordinator.start_capture()
            if not first_capture_id:
                first_capture_id = command_id
            assert command_id == first_capture_id
            command: control_pb2.CoordinatorMessage = await anext(responses)
            while command.WhichOneof("msg") != "command":
                command = await anext(responses)
            assert command.command.command_id == command_id
            assert command.command.type == control_pb2.COMMAND_TYPE_START
            assert len(capture_starts) == expected_count
            assert list(capture_starts[-1]) == [CameraMode.DUAL]
    finally:
        requests_finished.set()
        await responses.aclose()


@pytest.mark.anyio
async def test_slow_capture_start_callback_does_not_block_event_loop() -> None:
    """A capture boundary may wait without stalling other coordinator coroutines."""
    callback_started: threading.Event = threading.Event()
    callback_release: threading.Event = threading.Event()

    def slow_capture_start(_cameras: Sequence[CameraMode | str]) -> bool:
        callback_started.set()
        callback_release.wait(timeout=1.0)
        return True

    coordinator: CoordinatorServer = CoordinatorServer(
        on_capture_start=slow_capture_start
    )
    _install_connection(coordinator)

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
async def test_concurrent_capture_starts_share_one_preparation_and_command() -> None:
    """Concurrent callers coalesce onto one capture boundary and START."""
    callback_started: threading.Event = threading.Event()
    callback_release: threading.Event = threading.Event()
    preparations: list[list[CameraMode | str]] = []

    def prepare_capture(cameras: Sequence[CameraMode | str]) -> bool:
        preparations.append(list(cameras))
        callback_started.set()
        callback_release.wait(timeout=1.0)
        return True

    coordinator: CoordinatorServer = CoordinatorServer(on_capture_start=prepare_capture)
    command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] = asyncio.Queue()
    _install_connection(coordinator, command_queue)

    first_start: asyncio.Task[str] = asyncio.create_task(coordinator.start_capture())
    while not callback_started.is_set():
        await asyncio.sleep(0.01)
    second_start: asyncio.Task[str] = asyncio.create_task(coordinator.start_capture())
    await asyncio.sleep(0)
    callback_release.set()

    capture_ids: list[str] = list(await asyncio.gather(first_start, second_start))
    commands: list[control_pb2.CoordinatorMessage] = []
    while not command_queue.empty():
        commands.append(command_queue.get_nowait())

    assert capture_ids[0] == capture_ids[1]
    assert preparations == [[CameraMode.DUAL]]
    assert [message.command.command_id for message in commands] == [capture_ids[0]]
    assert [message.command.type for message in commands] == [control_pb2.COMMAND_TYPE_START]


@pytest.mark.anyio
async def test_node_joining_during_preparation_is_in_committed_application_id() -> None:
    """Preparation repeats for an enlarged membership before capture commit."""
    callback_started: threading.Event = threading.Event()
    callback_release: threading.Event = threading.Event()
    preparations: list[list[CameraMode | str]] = []

    def prepare_capture(cameras: Sequence[CameraMode | str]) -> bool:
        preparations.append(list(cameras))
        if len(preparations) == 1:
            callback_started.set()
            callback_release.wait(timeout=1.0)
        return True

    coordinator: CoordinatorServer = CoordinatorServer(on_capture_start=prepare_capture)
    _install_connection(coordinator)
    start_task: asyncio.Task[str] = asyncio.create_task(coordinator.start_capture())
    while not callback_started.is_set():
        await asyncio.sleep(0.01)
    second: NodeConnection = NodeConnection(
        token="connection-2",
        queue=asyncio.Queue(),
        peer="peer-2",
        hello=control_pb2.NodeHello(node_id="phone-2", camera="arkit-rgb"),
        generation=2,
    )
    coordinator.register_node(second)
    callback_release.set()

    capture_id: str = await start_task

    assert preparations[-1] == [CameraMode.DUAL, CameraMode.ARKIT]
    assert second.queue.get_nowait().command.command_id == capture_id


@pytest.mark.anyio
async def test_node_joining_after_capture_commit_does_not_rotate_again() -> None:
    """A late node receives the fixed capture START without a new boundary."""
    preparations: list[list[CameraMode | str]] = []

    def prepare_capture(cameras: Sequence[CameraMode | str]) -> bool:
        preparations.append(list(cameras))
        return True

    coordinator: CoordinatorServer = CoordinatorServer(
        on_capture_start=prepare_capture
    )
    _install_connection(coordinator)
    capture_id: str = await coordinator.start_capture()
    requests_finished: asyncio.Event = asyncio.Event()

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield control_pb2.NodeMessage(
            hello=control_pb2.NodeHello(
                protocol_version=control_pb2.PROTOCOL_VERSION_6,
                node_id="phone-2",
                camera="arkit-rgb",
            )
        )
        await requests_finished.wait()

    responses: AsyncIterator[control_pb2.CoordinatorMessage] = coordinator.Control(
        messages(), PeerContext("peer-late-join")
    )
    try:
        assert (await anext(responses)).WhichOneof("msg") == "welcome"
        command: control_pb2.CoordinatorMessage = await anext(responses)
        assert command.command.command_id == capture_id
        assert command.command.type == control_pb2.COMMAND_TYPE_START
        assert preparations == [[CameraMode.DUAL]]
    finally:
        requests_finished.set()
        await responses.aclose()


@pytest.mark.anyio
async def test_start_fails_retryably_when_control_changes_during_rotation() -> None:
    """Manual START never enters a queue superseded during its executor await."""
    coordinator: CoordinatorServer

    def supersede_connection(_cameras: Sequence[CameraMode | str]) -> bool:
        replacement: NodeConnection = NodeConnection(
            token="new-connection",
            queue=asyncio.Queue(),
            peer="new-peer",
            hello=control_pb2.NodeHello(node_id="phone-1"),
            generation=2,
        )
        coordinator.register_node(replacement)
        return True

    coordinator = CoordinatorServer(on_capture_start=supersede_connection)
    old_queue: asyncio.Queue[control_pb2.CoordinatorMessage] = asyncio.Queue()
    _install_connection(coordinator, old_queue)

    with pytest.raises(RuntimeError, match="connection changed.*retry"):
        await coordinator.start_capture()
    assert old_queue.empty()


@pytest.mark.anyio
async def test_failed_capture_preparation_does_not_enqueue_start_and_can_retry() -> None:
    """A failed recording boundary surfaces a retry and a healthy retry starts."""
    outcomes: list[bool] = [False, True]

    def prepare_capture(_cameras: Sequence[CameraMode | str]) -> bool:
        return outcomes.pop(0)

    coordinator: CoordinatorServer = CoordinatorServer(on_capture_start=prepare_capture)
    command_queue: asyncio.Queue[control_pb2.CoordinatorMessage] = asyncio.Queue()
    connection: NodeConnection = _install_connection(coordinator, command_queue)

    with pytest.raises(RuntimeError, match="preparation failed.*retry"):
        await coordinator.start_capture()
    assert command_queue.empty()
    assert connection.pending_commands == set()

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
            protocol_version=control_pb2.PROTOCOL_VERSION_6,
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
    assert all(
        not connection.pending_commands
        for connection in coordinator.node_registry.connections()
    )
