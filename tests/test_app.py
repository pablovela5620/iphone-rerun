"""Lifecycle tests for the coordinator application runtime."""

import asyncio
from pathlib import Path
import threading
import time
from dataclasses import replace
from typing import Any

import pytest

import iphone_rerun.app as app_module
from iphone_rerun.alignment import AlignmentCoordinator
from iphone_rerun.app import MODE_POLICIES, CoordinatorRuntime
from iphone_rerun.association import FrameAssociator
from iphone_rerun.fanout import ChunkFanout
from iphone_rerun.logging_queue import LoggingEnvelope
from iphone_rerun.node_health import CoordinatorHealth, NodeHealth
from iphone_rerun.samples import (
    ArkitPoseEvent,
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
    IMU_MOTION,
    POSE_ARKIT,
    VIDEO_ULTRAWIDE,
)
from iphone_rerun.status import CaptureStatus, SyncStatus
from support import FakePopen, FakeVideoLogger, make_runtime


class RecordingLogger(FakeVideoLogger):
    """Record multimodal logger calls made by a partially constructed runtime."""


class ArkitServer:
    """Expose the capture mode and accept association snapshots."""

    camera: CameraMode = CameraMode.ARKIT
    errors: list[str] = []

    def record_association_stats(self, _stats: Any) -> None:
        """Accept one association snapshot."""

    def record_logging_error(self, message: str) -> None:
        """Record one recoverable worker error."""
        self.errors.append(message)


def multimodal_events() -> tuple[PoseSampleEvent, DepthSampleEvent, ConfidenceSampleEvent]:
    """Build one exact-key ARKit pose/depth/confidence capture."""
    common: dict[str, Any] = {
        "node_id": "phone",
        "session_id": "session",
        "stream_epoch": 1,
        "sequence": 1,
        "capture_id": 1,
        "source_timestamp_ns": 1,
        "clock_domain_id": "mach_absolute",
        "receive_monotonic": 1.0,
        "admission_camera": CameraMode.ARKIT,
        "control_generation": 1,
    }
    return (
        ArkitPoseEvent(
            **common,
            stream_id=POSE_ARKIT,
            translation=(0.0, 0.0, 0.0),
            quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
            intrinsics_fx_fy_cx_cy=(1.0, 1.0, 0.0, 0.0),
            resolution_wh=(1, 1),
        ),
        DepthSampleEvent(
            **common,
            stream_id=DEPTH_ARKIT,
            width=1,
            height=1,
            row_stride_bytes=2,
            unit_scale=0.001,
            invalid_value=0,
            data=b"\x01\x00",
        ),
        ConfidenceSampleEvent(
            **common,
            stream_id=CONFIDENCE_ARKIT,
            width=1,
            height=1,
            row_stride_bytes=1,
            data=b"\x02",
        ),
    )


def test_mode_policies_exhaustively_define_association_behavior() -> None:
    """Every camera mode makes its video and pose association policy explicit."""
    assert set(MODE_POLICIES) == set(CameraMode)
    assert MODE_POLICIES[CameraMode.ARKIT].wants_video_association
    assert MODE_POLICIES[CameraMode.ARKIT].expects_pose
    assert not MODE_POLICIES[CameraMode.DUAL].wants_video_association
    assert not MODE_POLICIES[CameraMode.DUAL].expects_pose
    assert not MODE_POLICIES[CameraMode.ULTRAWIDE].wants_video_association
    assert not MODE_POLICIES[CameraMode.ULTRAWIDE].expects_pose


def test_node_table_renders_connected_and_disconnected_schema_eight_nodes() -> None:
    """Every node ever seen stays visible with health and sync quality."""
    health: CoordinatorHealth = CoordinatorHealth(
        state="capturing",
        session_id="session-1",
        capture=CaptureStatus(active=True, started_at=1.0, capture_id="capture-1"),
        nodes={
            "phone-streaming-1234": NodeHealth(
                state="streaming",
                node_id="phone-streaming-1234",
                model="iPhone 16 Pro",
                camera=CameraMode.ARKIT,
                approx_rate_hz=29.7,
                local_drops=2,
                observed_drops=3,
                sync=SyncStatus(
                    offset_ns=-1_250_000,
                    uncertainty_ns=420_000,
                    synchronized=True,
                ),
            ),
            "phone-disconnected-5678": NodeHealth(
                state="disconnected",
                node_id="phone-disconnected-5678",
                model="iPhone 15 Pro",
                camera=CameraMode.DUAL,
            ),
        },
    )

    table: str = app_module.node_table_markdown(health)

    assert "phone-streaming-1234" in table
    assert "iPhone 16 Pro" in table
    assert "arkit-rgb" in table
    assert "🔵 streaming" in table
    assert "29.7 Hz / 5 drops" in table
    assert "-1.25 ms ±0.42 ms" in table
    assert "phone-disconnected-5678" in table
    assert "⚫ disconnected" in table
    assert "arrival" in table


def test_status_markdown_reuses_a_materialized_health_snapshot() -> None:
    """UI refresh can render status and nodes from one server snapshot."""
    health: CoordinatorHealth = CoordinatorHealth(
        state="idle",
        session_id="session-1",
        capture=CaptureStatus(active=False, started_at=None, capture_id="capture-1"),
        nodes={},
    )

    class SnapshotServer:
        auto_start: bool = False

        @property
        def health(self) -> CoordinatorHealth:
            raise AssertionError("health snapshot was materialized twice")

    runtime: CoordinatorRuntime = make_runtime(server=SnapshotServer())

    markdown: str = runtime.status_markdown(health)

    assert "idle" in markdown
    assert "session-1" in markdown
    assert "capture-1" in markdown


def test_coordinator_ui_has_node_list_and_no_per_node_configuration() -> None:
    """The UI exposes only session capture controls beside the persistent roster."""
    health: CoordinatorHealth = CoordinatorHealth(
        state="idle",
        session_id="session-1",
        capture=CaptureStatus(active=False, started_at=None, capture_id="capture-1"),
        nodes={
            "phone-a": NodeHealth(state="ready", node_id="phone-a", model="iPhone A"),
            "phone-b": NodeHealth(
                state="disconnected",
                node_id="phone-b",
                model="iPhone B",
            ),
        },
    )

    class FakeRuntime(CoordinatorRuntime):
        server: Any = type("Server", (), {"health": health})()

        def __init__(self) -> None:
            """Skip coordinator resources for static UI inspection."""

        def status_markdown(self, health: CoordinatorHealth | None = None) -> str:
            return "coordinator status"

        def start_capture(self) -> str:
            return "started"

        def stop_capture(self) -> str:
            return "stopped"

        def free_node_storage(self) -> str:
            return "delete-requested"

        def stream_chunks(self) -> Any:
            yield b"chunk"

    blocks = app_module.build_app(FakeRuntime())
    config: dict[str, Any] = blocks.get_config_file()
    components: list[dict[str, Any]] = config["components"]
    markdown: str = "\n".join(
        str(component.get("props", {}).get("value", ""))
        for component in components
        if component["type"] == "markdown"
    )
    button_labels: list[str] = [
        str(component.get("props", {}).get("value", ""))
        for component in components
        if component["type"] == "button"
    ]

    assert "## Nodes" in markdown
    assert "phone-a" in markdown
    assert "phone-b" in markdown
    assert button_labels == ["Start capture", "Stop capture", "Free node storage"]
    assert all(component["type"] != "checkbox" for component in components)
    assert all(
        dependency.get("api_name") != "apply_configuration"
        for dependency in config["dependencies"]
    )


def test_runtime_controls_use_session_broadcast_api() -> None:
    """The session controls call the coordinator's broadcast boundaries."""
    calls: list[str] = []

    class BroadcastServer:
        async def start_capture(self) -> str:
            calls.append("start-broadcast")
            return "capture-1"

        async def stop_capture(self) -> str:
            calls.append("stop-broadcast")
            return "stop-1"

        async def request_delete_recordings(self) -> str:
            calls.append("delete-broadcast")
            return "delete-1"

    loop: asyncio.AbstractEventLoop = asyncio.new_event_loop()
    runtime: CoordinatorRuntime = make_runtime(server=BroadcastServer(), loop=loop)
    loop_thread: threading.Thread = threading.Thread(target=loop.run_forever)
    loop_thread.start()
    try:
        assert runtime.start_capture() == "capture-1"
        assert runtime.stop_capture() == "stop-1"
        assert runtime.free_node_storage() == "delete-1"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=1.0)
        loop.close()

    assert calls == ["start-broadcast", "stop-broadcast", "delete-broadcast"]


@pytest.mark.parametrize("pose_first", [True, False])
def test_arkit_depth_and_confidence_log_once_on_posed_paths(pose_first: bool) -> None:
    """ARKit arrival order never creates standalone or duplicate image logs."""
    logger: RecordingLogger = RecordingLogger()
    runtime: CoordinatorRuntime = make_runtime(logger=logger, server=ArkitServer())
    logging_thread: threading.Thread = threading.Thread(target=runtime._logging_forever)
    logging_thread.start()
    pose: PoseSampleEvent
    depth: DepthSampleEvent
    confidence: ConfidenceSampleEvent
    pose, depth, confidence = multimodal_events()

    if pose_first:
        runtime._on_pose(pose)
        runtime._on_depth(depth)
        runtime._on_confidence(confidence)
    else:
        runtime._on_confidence(confidence)
        runtime._on_depth(depth)
        runtime._on_pose(pose)

    deadline: float = time.monotonic() + 1.0
    while len(logger.depth_calls) < 1 or len(logger.confidence_calls) < 1:
        if time.monotonic() >= deadline:
            raise AssertionError("logging worker did not process multimodal events")
        time.sleep(0.01)
    runtime._stop_event.set()
    logging_thread.join(timeout=1.0)
    assert logger.depth_calls == [True]
    assert logger.confidence_calls == [True]


def test_orphaned_confidence_is_counted_and_never_logged() -> None:
    """Confidence needs exact, same-sized depth before reaching Rerun."""
    logger: RecordingLogger = RecordingLogger()
    runtime: CoordinatorRuntime = make_runtime(
        logger=logger,
        server=ArkitServer(),
        associator=FrameAssociator(max_pending=1),
    )
    _pose, _depth, confidence = multimodal_events()
    later: ConfidenceSampleEvent = replace(confidence, sequence=2, capture_id=2)

    runtime._log_event(LoggingEnvelope(confidence, CameraMode.ARKIT, 1, 0))
    runtime._log_event(LoggingEnvelope(later, CameraMode.ARKIT, 1, 0))

    assert logger.confidence_calls == []
    assert runtime.associator.orphan_confidence_count == 1


def test_queued_video_uses_camera_captured_at_admission() -> None:
    """A later mode change cannot reclassify an already accepted sample."""
    logger: RecordingLogger = RecordingLogger()
    runtime: CoordinatorRuntime = make_runtime(logger=logger, server=ArkitServer())
    sample: VideoSampleEvent = VideoSampleEvent(
        node_id="phone", stream_id=VIDEO_ULTRAWIDE, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1,
        clock_domain_id="clock", receive_monotonic=1.0,
        admission_camera=CameraMode.ARKIT, control_generation=1,
        keyframe=True, codec_config_id=1, payload=b"frame", send_timestamp_ns=2,
    )
    runtime.server.camera = CameraMode.ULTRAWIDE

    runtime._log_event(LoggingEnvelope(sample, sample.admission_camera, 1, 0))

    assert logger.video_cameras == [CameraMode.ARKIT]


def test_current_generation_feeds_alignment_only_after_normal_logging() -> None:
    """Calibration, pose, and video reach alignment after their normal log calls."""
    order: list[str] = []

    class OrderedLogger(RecordingLogger):
        def on_calibration(self, event: CalibrationEvent) -> None:
            order.append("log-calibration")
            super().on_calibration(event)

        def log_pose(self, event: PoseSampleEvent) -> None:
            order.append("log-pose")
            super().log_pose(event)

        def log_video(self, event: VideoSampleEvent, *, camera: str | CameraMode) -> None:
            order.append("log-video")
            super().log_video(event, camera=camera)

    class RecordingAlignment(AlignmentCoordinator):
        def __init__(self) -> None:
            self._test_capture_id: str | None = None

        @property
        def capture_id(self) -> str | None:
            return self._test_capture_id

        def start_capture(self, capture_id: str) -> None:
            self._test_capture_id = capture_id
            order.append("start-alignment")

        def observe_calibration(self, _event: CalibrationEvent) -> None:
            order.append("align-calibration")

        def observe_pose(self, _event: ArkitPoseEvent) -> None:
            order.append("align-pose")

        def offer_video(self, _event: VideoSampleEvent, _mode: CameraMode | str) -> None:
            order.append("offer-video")

    health: CoordinatorHealth = CoordinatorHealth(
        state="capturing",
        session_id="session",
        capture=CaptureStatus(active=True, started_at=1.0, capture_id="capture-1"),
        nodes={},
    )

    class ActiveServer(ArkitServer):
        pass

    server: ActiveServer = ActiveServer()
    server.health = health
    runtime: CoordinatorRuntime = make_runtime(
        logger=OrderedLogger(),
        server=server,
        alignment=RecordingAlignment(),
    )
    pose, _depth, _confidence = multimodal_events()
    calibration: CalibrationEvent = CalibrationEvent(
        node_id="phone",
        session_id="session",
        stream_epoch=1,
        stream_id="video/wide",
        intrinsics_fx_fy_cx_cy=(1.0, 1.0, 0.0, 0.0),
        resolution_wh=(1, 1),
        parent_stream_id="",
        parent_from_camera=(),
        calibration_id=1,
    )
    video: VideoSampleEvent = VideoSampleEvent(
        node_id="phone",
        stream_id="video/wide",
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

    runtime._log_event(LoggingEnvelope.for_calibration(calibration, 0))
    runtime._log_event(LoggingEnvelope(pose, CameraMode.ARKIT, 1, 0))
    runtime._log_event(LoggingEnvelope(video, CameraMode.ARKIT, 1, 0))

    assert order == [
        "start-alignment",
        "log-calibration",
        "align-calibration",
        "log-pose",
        "align-pose",
        "log-video",
        "offer-video",
    ]


def test_rotation_discards_queued_and_in_flight_events_from_previous_recording() -> None:
    """A stale logging backlog cannot seed a newly rotated recording."""

    class BoundaryLogger(RecordingLogger):
        def __init__(self) -> None:
            super().__init__()
            self.recording_id: str = "recording-1"
            self.imu_timestamps: list[int] = []

        def rotate_recording(self, _camera_mode: str | None = None) -> str:
            self.recording_id = "recording-2"
            return self.recording_id

        def log_imu(self, event: ImuSampleEvent) -> None:
            self.imu_timestamps.append(event.source_timestamp_ns)

    logger: BoundaryLogger = BoundaryLogger()
    runtime: CoordinatorRuntime = make_runtime(logger=logger, queue_capacity=2)
    old: ImuSampleEvent = ImuSampleEvent(
        node_id="phone", stream_id=IMU_MOTION, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1,
        clock_domain_id="clock", receive_monotonic=1.0,
        admission_camera=CameraMode.ARKIT, control_generation=1,
        acceleration_xyz=(0.0, 0.0, 1.0), angular_velocity_xyz=(0.0, 0.0, 0.0),
    )
    runtime._on_imu(old)
    in_flight: LoggingEnvelope = LoggingEnvelope(
        old, CameraMode.ARKIT, 1, recording_generation=0
    )

    runtime._rotate_recording(["arkit-rgb"])
    runtime._log_event(in_flight)
    assert runtime._logging_queue.get(timeout=0.0) is None

    new: ImuSampleEvent = replace(
        old,
        stream_epoch=2,
        sequence=1,
        capture_id=1,
        source_timestamp_ns=100,
    )
    runtime._on_imu(new)
    current: LoggingEnvelope = runtime._logging_queue.get(timeout=0.0)  # type: ignore[assignment]
    runtime._log_event(current)

    assert logger.imu_timestamps == [100]


def test_rotation_is_skipped_when_previous_generation_logging_is_stuck(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A wedged logging call cannot indefinitely block a capture boundary."""

    class BoundaryLogger(RecordingLogger):
        def rotate_recording(self, _camera_mode: str | None = None) -> str:
            self.recording_id = "recording-2"
            return self.recording_id

    logger: BoundaryLogger = BoundaryLogger()
    runtime: CoordinatorRuntime = make_runtime(
        logger=logger,
        logging_generation=7,
        logging_in_flight=1,
        queue_capacity=2,
    )

    started_at: float = time.monotonic()
    rotated: bool = runtime._rotate_recording(["rear-dual"])
    elapsed: float = time.monotonic() - started_at

    assert elapsed < 2.5
    assert rotated is False
    assert runtime._logging_generation == 7
    assert logger.recording_id == "recording-test"
    assert "stuck" in capsys.readouterr().out


def test_rotation_failure_keeps_current_recording(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed finite stream flush degrades START without replacing the sink."""

    class FailingLogger(RecordingLogger):
        def rotate_recording(self, _camera_mode: str | None = None) -> str:
            raise RuntimeError("flush timed out")

    logger: FailingLogger = FailingLogger()
    runtime: CoordinatorRuntime = make_runtime(
        logger=logger,
        logging_generation=1,
        queue_capacity=2,
    )

    rotated: bool = runtime._rotate_recording(["arkit-rgb"])

    assert rotated is False
    assert runtime._logging_generation == 1
    assert logger.recording_id == "recording-test"
    assert "rotation failed" in capsys.readouterr().out


def test_rotation_retires_alignment_generation_after_failed_drain() -> None:
    """A wedged alignment worker is fenced before the viewer recording rotates."""
    calls: list[str] = []

    class BoundaryLogger(RecordingLogger):
        def rotate_recording(self, _camera_mode: str | None = None) -> str:
            calls.append("rotate")
            self.recording_id = "recording-2"
            return self.recording_id

    class StuckAlignment(AlignmentCoordinator):
        def __init__(self) -> None:
            pass

        def wait_idle(self) -> bool:
            calls.append("wait")
            return False

        def retire_generation(self) -> None:
            calls.append("retire")

        def persist(self) -> None:
            calls.append("persist")

    runtime: CoordinatorRuntime = make_runtime(
        logger=BoundaryLogger(),
        alignment=StuckAlignment(),
    )

    assert runtime._rotate_recording([CameraMode.ARKIT])
    assert calls == ["wait", "retire", "persist", "rotate"]


def test_stale_dispatch_updates_association_through_one_generation_gate() -> None:
    """A stale direct dispatch keeps association state but emits no logger calls."""
    logger: RecordingLogger = RecordingLogger()
    runtime: CoordinatorRuntime = make_runtime(
        logger=logger,
        server=ArkitServer(),
        logging_generation=1,
    )
    pose, _depth, _confidence = multimodal_events()
    envelope: LoggingEnvelope = LoggingEnvelope(pose, CameraMode.ARKIT, 1, 0)
    gate_calls: list[LoggingEnvelope] = []

    def stale_gate(candidate: LoggingEnvelope) -> bool:
        gate_calls.append(candidate)
        return False

    runtime._is_current_logging_generation = stale_gate  # type: ignore[method-assign]

    runtime._log_current_event(envelope)

    assert runtime.associator.orphan_pose_count == 1
    assert gate_calls == [envelope]
    assert logger.pose_calls == 0
    assert logger.depth_calls == []
    assert logger.confidence_calls == []


def test_calibration_is_generation_stamped_and_logged_by_worker() -> None:
    """Control-loop calibration admission never calls the shared logger directly."""

    class CalibrationLogger(RecordingLogger):
        def __init__(self) -> None:
            super().__init__()
            self.calibrations: list[CalibrationEvent] = []

        def on_calibration(self, event: CalibrationEvent) -> None:
            self.calibrations.append(event)

    logger: CalibrationLogger = CalibrationLogger()
    runtime: CoordinatorRuntime = make_runtime(
        logger=logger,
        logging_generation=4,
        queue_capacity=1,
    )
    calibration: CalibrationEvent = CalibrationEvent(
        node_id="phone",
        session_id="session",
        stream_epoch=2,
        stream_id="video/wide",
        intrinsics_fx_fy_cx_cy=(1.0, 1.0, 0.5, 0.5),
        resolution_wh=(2, 2),
        parent_stream_id="",
        parent_from_camera=(),
        calibration_id=1,
    )

    runtime._on_calibration(calibration)
    assert logger.calibrations == []
    envelope: LoggingEnvelope | None = runtime._logging_queue.get(timeout=0.0)
    assert envelope is not None and envelope.recording_generation == 4
    assert envelope.camera is None
    assert envelope.control_generation == calibration.control_generation
    runtime._log_event(envelope)
    assert logger.calibrations == [calibration]


def test_logging_worker_survives_one_event_exception() -> None:
    """A malformed event is counted while the worker keeps draining."""
    class FlakyLogger(RecordingLogger):
        def __init__(self) -> None:
            super().__init__()
            self.imu_calls: int = 0

        def log_imu(self, _event: ImuSampleEvent) -> None:
            self.imu_calls += 1
            if self.imu_calls == 1:
                raise ValueError("bad sample")

    logger: FlakyLogger = FlakyLogger()
    server: ArkitServer = ArkitServer()
    server.errors = []
    runtime: CoordinatorRuntime = make_runtime(
        logger=logger,
        server=server,
        queue_capacity=2,
    )
    first: ImuSampleEvent = ImuSampleEvent(
        node_id="phone", stream_id=IMU_MOTION, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1,
        clock_domain_id="clock", receive_monotonic=1.0,
        admission_camera=CameraMode.ARKIT, control_generation=1,
        acceleration_xyz=(0.0, 0.0, 1.0), angular_velocity_xyz=(0.0, 0.0, 0.0),
    )
    second: ImuSampleEvent = replace(first, sequence=2, capture_id=2)
    worker: threading.Thread = threading.Thread(target=runtime._logging_forever)
    worker.start()
    runtime._on_imu(first)
    runtime._on_imu(second)
    deadline: float = time.monotonic() + 1.0
    while logger.imu_calls < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    runtime._stop_event.set()
    worker.join(timeout=1.0)

    assert logger.imu_calls == 2
    assert runtime._logging_failed_events == 1
    assert server.errors == ["logging event dropped: bad sample"]


def test_receive_latency_tracks_only_oldest_sample_since_drain() -> None:
    """Latency bookkeeping remains constant-size while preserving the oldest time."""
    runtime: CoordinatorRuntime = make_runtime()

    runtime._track_receive(4.0)
    runtime._track_receive(5.0)

    assert runtime._oldest_pending_receive_monotonic == 4.0


def test_rrd_tee_enforces_cap_against_existing_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Append-mode tee accounting includes existing bytes and never crosses the cap."""
    class ReplayLogger(RecordingLogger):
        def replay_static_state(self) -> None:
            pass

    path: Path = tmp_path / "evidence.rrd"
    path.write_bytes(b"1234")
    fanout: ChunkFanout = ChunkFanout()
    runtime: CoordinatorRuntime = make_runtime(logger=ReplayLogger(), fanout=fanout)
    monkeypatch.setattr(app_module, "RRD_TEE_MAX_BYTES", 5)
    tee_thread: threading.Thread = threading.Thread(target=runtime._tee_rrd_forever, args=(path,))
    tee_thread.start()
    deadline: float = time.monotonic() + 1.0
    while fanout.subscriber_count() == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    fanout.publish(b"abcd")
    runtime._stop_event.set()
    tee_thread.join(timeout=1.5)

    assert not tee_thread.is_alive()
    assert path.read_bytes() == b"1234a"


def test_imu_admission_returns_promptly_while_depth_logging_is_slow() -> None:
    """A slow image logger never serializes the high-rate IMU admission path."""
    depth_started: threading.Event = threading.Event()
    release_depth: threading.Event = threading.Event()

    class SlowLogger(RecordingLogger):
        def log_arkit_depth(
            self,
            event: DepthSampleEvent,
            pose: ArkitPoseEvent | None,
        ) -> None:
            depth_started.set()
            release_depth.wait(timeout=1.0)
            super().log_arkit_depth(event, pose)

        def log_imu(self, _event: ImuSampleEvent) -> None:
            """Accept one IMU sample."""

    runtime: CoordinatorRuntime = make_runtime(logger=SlowLogger(), server=ArkitServer())
    pose: PoseSampleEvent
    depth: DepthSampleEvent
    confidence: ConfidenceSampleEvent
    pose, depth, confidence = multimodal_events()
    imu: ImuSampleEvent = ImuSampleEvent(
        node_id="phone",
        stream_id=IMU_MOTION,
        session_id="session",
        stream_epoch=1,
        sequence=1,
        capture_id=1,
        source_timestamp_ns=1,
        clock_domain_id="mach_absolute",
        receive_monotonic=1.0,
        acceleration_xyz=(0.0, 0.0, 1.0),
        angular_velocity_xyz=(0.0, 0.0, 0.0),
    )
    logging_thread: threading.Thread = threading.Thread(target=runtime._logging_forever)
    logging_thread.start()
    runtime._on_depth(depth)
    assert depth_started.wait(timeout=1.0)
    release_timer: threading.Timer = threading.Timer(0.3, release_depth.set)
    release_timer.start()

    started_at: float = time.monotonic()
    runtime._on_imu(imu)
    elapsed: float = time.monotonic() - started_at

    release_depth.set()
    release_timer.join()
    runtime._stop_event.set()
    logging_thread.join(timeout=1.0)
    assert elapsed < 0.05


def test_runtime_close_unregisters_and_stops_server_loop() -> None:
    """Closing the runtime releases discovery, gRPC, and its loop thread."""
    calls: list[str] = []

    class FakeChildProcess(FakePopen):
        def wait(self, timeout: float | None = None) -> int:
            assert timeout == 5.0
            calls.append("unregister")
            return super().wait(timeout)

    class FakeServer:
        async def stop(self) -> None:
            calls.append("server-stop")

    child: FakeChildProcess = FakeChildProcess()
    advertiser: app_module.ServiceAdvertiser = app_module.ServiceAdvertiser(port=59999)
    runtime: CoordinatorRuntime = make_runtime(
        advertiser=advertiser,
        server=FakeServer(),
        loop=asyncio.new_event_loop(),
        _close_condition=threading.Condition(),
        _closing=False,
        _closed=False,
        _worker_threads=[],
    )
    runtime.advertiser._process = child  # type: ignore[assignment]
    runtime.thread = threading.Thread(target=runtime.loop.run_forever)
    runtime.thread.start()

    runtime.close()

    assert calls == ["unregister", "server-stop"]
    assert child.terminated
    assert runtime._stop_event.is_set()
    assert not runtime.loop.is_running()
    assert not runtime.thread.is_alive()
    runtime.loop.close()


def test_concurrent_runtime_close_waits_for_cleanup_completion() -> None:
    """A second close cannot mistake cleanup-started for cleanup-finished."""
    entered: threading.Event = threading.Event()
    release: threading.Event = threading.Event()
    server_stops: list[bool] = []

    class BlockingAdvertiser:
        def unregister(self) -> None:
            entered.set()
            assert release.wait(timeout=1.0)

    class FakeServer:
        async def stop(self) -> None:
            server_stops.append(True)

    runtime: CoordinatorRuntime = make_runtime(
        advertiser=BlockingAdvertiser(),
        server=FakeServer(),
        loop=asyncio.new_event_loop(),
        _close_condition=threading.Condition(),
        _closing=False,
        _closed=False,
        _worker_threads=[],
    )
    runtime.thread = threading.Thread(target=runtime.loop.run_forever)
    runtime.thread.start()
    first = threading.Thread(target=runtime.close)
    second = threading.Thread(target=runtime.close)

    first.start()
    assert entered.wait(timeout=1.0)
    second.start()
    time.sleep(0.02)
    assert second.is_alive()
    release.set()
    first.join(timeout=1.0)
    second.join(timeout=1.0)

    assert not first.is_alive()
    assert not second.is_alive()
    assert server_stops == [True]
    runtime.loop.close()


def test_main_closes_runtime_on_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactive shutdown always invokes the coordinated cleanup path."""
    closed: list[bool] = []
    auto_start_values: list[bool] = []

    class FakeRuntime(CoordinatorRuntime):
        def __init__(self, auto_start: bool = False, **_kwargs: Any) -> None:
            auto_start_values.append(auto_start)

        def close(self) -> None:
            closed.append(True)

    class FakeApp(app_module.gr.Blocks):
        def launch(self, **_kwargs: object) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(app_module, "CoordinatorRuntime", FakeRuntime)
    monkeypatch.setenv("IPHONE_RERUN_AUTO_START", "TrUe")
    fake_app: FakeApp = object.__new__(FakeApp)
    monkeypatch.setattr(app_module, "build_app", lambda _runtime: fake_app)

    app_module.main()

    assert closed == [True]
    assert auto_start_values == [True]


def test_main_exits_cleanly_when_coordinator_advertisement_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A single-coordinator refusal exits with its message and no traceback."""
    message: str = (
        "another coordinator is already advertising at studio.local:50051; "
        "stop it first or set IPHONE_RERUN_ALLOW_MULTIPLE_COORDINATORS=1"
    )

    class RefusedRuntime:
        def __init__(self, auto_start: bool = False, **_kwargs: Any) -> None:
            raise app_module.CoordinatorAlreadyAdvertisingError(message)

    monkeypatch.setattr(app_module, "CoordinatorRuntime", RefusedRuntime)

    with pytest.raises(SystemExit) as exit_info:
        app_module.main()

    assert exit_info.value.code == 1
    assert capsys.readouterr().out.strip() == message


def test_main_exits_cleanly_when_mdns_startup_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A missing browse tool reaches the operator without a traceback."""
    message: str = "avahi-browse not found; run the coordinator through pixi"

    class FailedRuntime:
        def __init__(self, auto_start: bool = False, **_kwargs: Any) -> None:
            raise RuntimeError(message)

    monkeypatch.setattr(app_module, "CoordinatorRuntime", FailedRuntime)

    with pytest.raises(SystemExit) as exit_info:
        app_module.main()

    assert exit_info.value.code == 1
    assert capsys.readouterr().out.strip() == message


def test_main_installs_sigterm_handler_before_runtime_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup children are never created before SIGTERM is handled."""
    events: list[str] = []

    class FailedRuntime:
        def __init__(self, auto_start: bool = False, **_kwargs: Any) -> None:
            events.append("runtime")
            raise RuntimeError("startup failed")

    def install(_signum: int, _handler: object) -> None:
        events.append("signal")

    monkeypatch.setattr(app_module.signal, "signal", install)
    monkeypatch.setattr(app_module, "CoordinatorRuntime", FailedRuntime)

    with pytest.raises(SystemExit):
        app_module.main()

    assert events == ["signal", "runtime"]


def test_sigterm_during_runtime_construction_finishes_startup_then_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A startup SIGTERM cannot orphan resources created by the constructor."""
    handlers: dict[int, Any] = {}
    events: list[str] = []

    class SignalledRuntime:
        def __init__(self, auto_start: bool = False, **_kwargs: Any) -> None:
            events.append("constructing")
            handler = handlers[app_module.signal.SIGTERM]
            handler(app_module.signal.SIGTERM, None)
            events.append("constructed")

        def close(self) -> None:
            events.append("closed")

    monkeypatch.setattr(app_module.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(app_module, "CoordinatorRuntime", SignalledRuntime)

    with pytest.raises(SystemExit) as exit_info:
        app_module.main()

    assert exit_info.value.code == 0
    assert events == ["constructing", "constructed", "closed"]


def test_main_sigterm_handler_defers_cleanup_until_finally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM requests exit and coordinated cleanup runs outside the handler."""
    handlers: dict[int, Any] = {}
    closed: list[bool] = []

    class FakeRuntime(CoordinatorRuntime):
        def __init__(self, auto_start: bool = False, **_kwargs: Any) -> None:
            pass

        def close(self) -> None:
            if not closed:
                closed.append(True)

    class FakeApp(app_module.gr.Blocks):
        def launch(self, **_kwargs: object) -> None:
            handler = handlers[app_module.signal.SIGTERM]
            handler(app_module.signal.SIGTERM, None)

    monkeypatch.setattr(app_module, "CoordinatorRuntime", FakeRuntime)
    monkeypatch.setattr(app_module.signal, "signal", handlers.__setitem__)
    fake_app: FakeApp = object.__new__(FakeApp)
    monkeypatch.setattr(app_module, "build_app", lambda _runtime: fake_app)

    with pytest.raises(SystemExit) as exit_info:
        app_module.main()

    assert exit_info.value.code == 0
    assert closed == [True]
