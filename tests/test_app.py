"""Lifecycle tests for the coordinator application runtime."""

import asyncio
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from typing import Any

import pytest

import iphone_rerun.app as app_module
from iphone_rerun.app import ARKIT_CAMERA, MODE_POLICIES, CoordinatorRuntime
from iphone_rerun.association import FrameAssociator
from iphone_rerun.rerun_stream import DisposableEventQueue, LoggingEnvelope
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


class RecordingLogger:
    """Record multimodal logger calls made by a partially constructed runtime."""

    def __init__(self) -> None:
        self.recording_id: str = "recording-test"
        self.depth_calls: list[bool] = []
        self.confidence_calls: list[bool] = []
        self.video_cameras: list[str] = []
        self.pose_calls: int = 0

    def log_pose(self, _event: PoseSampleEvent) -> None:
        """Accept one pose without recording extra detail."""
        self.pose_calls += 1

    def log_imu(self, _event: ImuSampleEvent) -> None:
        """Accept one IMU sample without recording extra detail."""

    def on_calibration(self, _event: CalibrationEvent) -> None:
        """Accept one calibration without recording extra detail."""

    def log_video(self, _event: VideoSampleEvent, *, camera: str) -> None:
        """Record the immutable admission camera used for video."""
        self.video_cameras.append(camera)

    def log_arkit_depth(
        self,
        _event: DepthSampleEvent,
        pose: ArkitPoseEvent | None,
    ) -> None:
        """Record the chosen depth path."""
        self.depth_calls.append(pose is not None)

    def log_lidar_depth(self, _event: DepthSampleEvent) -> None:
        """Record one dual-LiDAR depth call."""
        self.depth_calls.append(False)

    def log_depth_pinhole(
        self,
        _event: DepthSampleEvent,
        _pose: ArkitPoseEvent,
    ) -> None:
        """Accept a delayed low-resolution pinhole backfill."""

    def log_confidence(
        self,
        _event: ConfidenceSampleEvent,
        *,
        associated_with_depth: bool,
    ) -> None:
        """Record the chosen confidence path."""
        self.confidence_calls.append(associated_with_depth)


class ArkitServer:
    """Expose the capture mode and accept association snapshots."""

    camera: str = ARKIT_CAMERA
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
        "admission_camera": ARKIT_CAMERA,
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


@pytest.mark.parametrize("pose_first", [True, False])
def test_arkit_depth_and_confidence_log_once_on_posed_paths(pose_first: bool) -> None:
    """ARKit arrival order never creates standalone or duplicate image logs."""
    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: RecordingLogger = RecordingLogger()
    runtime.logger = logger  # type: ignore[assignment]
    runtime.server = ArkitServer()  # type: ignore[assignment]
    runtime.associator = FrameAssociator()
    runtime._associated_depth_logged = OrderedDict()
    runtime._associated_confidence_logged = OrderedDict()
    runtime._association_epochs = {}
    runtime._latency_lock = threading.Lock()
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 0
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._oldest_pending_receive_monotonic = None
    runtime._logging_queue = DisposableEventQueue(capacity=1024)
    runtime._stop_event = threading.Event()
    runtime._logging_failed_events = 0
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
    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: RecordingLogger = RecordingLogger()
    runtime.logger = logger  # type: ignore[assignment]
    runtime.server = ArkitServer()  # type: ignore[assignment]
    runtime.associator = FrameAssociator(max_pending=1)
    runtime._associated_depth_logged = OrderedDict()
    runtime._associated_confidence_logged = OrderedDict()
    runtime._association_epochs = {}
    runtime._latency_lock = threading.Lock()
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 0
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._oldest_pending_receive_monotonic = None
    _pose, _depth, confidence = multimodal_events()
    later: ConfidenceSampleEvent = replace(confidence, sequence=2, capture_id=2)

    runtime._log_event(LoggingEnvelope(confidence, ARKIT_CAMERA, 1, 0))
    runtime._log_event(LoggingEnvelope(later, ARKIT_CAMERA, 1, 0))

    assert logger.confidence_calls == []
    assert runtime.associator.orphan_confidence_count == 1


def test_queued_video_uses_camera_captured_at_admission() -> None:
    """A later mode change cannot reclassify an already accepted sample."""
    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: RecordingLogger = RecordingLogger()
    runtime.logger = logger  # type: ignore[assignment]
    runtime.server = ArkitServer()  # type: ignore[assignment]
    runtime.associator = FrameAssociator()
    runtime._associated_depth_logged = OrderedDict()
    runtime._associated_confidence_logged = OrderedDict()
    runtime._association_epochs = {}
    runtime._latency_lock = threading.Lock()
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 0
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._oldest_pending_receive_monotonic = None
    sample: VideoSampleEvent = VideoSampleEvent(
        node_id="phone", stream_id=VIDEO_ULTRAWIDE, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1,
        clock_domain_id="clock", receive_monotonic=1.0,
        admission_camera=ARKIT_CAMERA, control_generation=1,
        keyframe=True, codec_config_id=1, payload=b"frame", send_timestamp_ns=2,
    )
    runtime.server.camera = CameraMode.ULTRAWIDE

    runtime._log_event(LoggingEnvelope(sample, sample.admission_camera, 1, 0))

    assert logger.video_cameras == [ARKIT_CAMERA]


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

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: BoundaryLogger = BoundaryLogger()
    runtime.logger = logger  # type: ignore[assignment]
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 0
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._logging_queue = DisposableEventQueue(capacity=2)
    runtime.associator = FrameAssociator()
    runtime._associated_depth_logged = OrderedDict()
    runtime._associated_confidence_logged = OrderedDict()
    runtime._association_epochs = {}
    runtime._latency_lock = threading.Lock()
    runtime._oldest_pending_receive_monotonic = None
    old: ImuSampleEvent = ImuSampleEvent(
        node_id="phone", stream_id=IMU_MOTION, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1,
        clock_domain_id="clock", receive_monotonic=1.0,
        admission_camera=ARKIT_CAMERA, control_generation=1,
        acceleration_xyz=(0.0, 0.0, 1.0), angular_velocity_xyz=(0.0, 0.0, 0.0),
    )
    runtime._on_imu(old)
    in_flight: LoggingEnvelope = LoggingEnvelope(
        old, ARKIT_CAMERA, 1, recording_generation=0
    )

    runtime._rotate_recording("arkit-rgb")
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

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: BoundaryLogger = BoundaryLogger()
    runtime.logger = logger  # type: ignore[assignment]
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 7
    runtime._logging_in_flight = 1
    runtime._logging_rotating = False
    runtime._logging_queue = DisposableEventQueue(capacity=2)

    started_at: float = time.monotonic()
    rotated: bool = runtime._rotate_recording("rear-dual")
    elapsed: float = time.monotonic() - started_at

    assert elapsed < 2.5
    assert rotated is False
    assert runtime._logging_generation == 7
    assert logger.recording_id == "recording-test"
    assert "generation 7 is stuck" in capsys.readouterr().out


def test_rotation_failure_keeps_current_recording(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed finite stream flush degrades START without replacing the sink."""

    class FailingLogger(RecordingLogger):
        def rotate_recording(self, _camera_mode: str | None = None) -> str:
            raise RuntimeError("flush timed out")

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: FailingLogger = FailingLogger()
    runtime.logger = logger  # type: ignore[assignment]
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 1
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._logging_queue = DisposableEventQueue(capacity=2)

    rotated: bool = runtime._rotate_recording("arkit-rgb")

    assert rotated is False
    assert runtime._logging_generation == 1
    assert logger.recording_id == "recording-test"
    assert "viewer rotation failed: flush timed out" in capsys.readouterr().out


def test_stale_dispatch_updates_association_through_one_generation_gate() -> None:
    """A stale direct dispatch keeps association state but emits no logger calls."""
    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: RecordingLogger = RecordingLogger()
    runtime.logger = logger  # type: ignore[assignment]
    runtime.server = ArkitServer()  # type: ignore[assignment]
    runtime.associator = FrameAssociator()
    runtime._associated_depth_logged = OrderedDict()
    runtime._associated_confidence_logged = OrderedDict()
    runtime._association_epochs = {}
    runtime._latency_lock = threading.Lock()
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 1
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._oldest_pending_receive_monotonic = None
    pose, _depth, _confidence = multimodal_events()
    envelope: LoggingEnvelope = LoggingEnvelope(pose, ARKIT_CAMERA, 1, 0)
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

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: CalibrationLogger = CalibrationLogger()
    runtime.logger = logger  # type: ignore[assignment]
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 4
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._logging_queue = DisposableEventQueue(capacity=1)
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
    assert envelope.control_generation is None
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

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    logger: FlakyLogger = FlakyLogger()
    server: ArkitServer = ArkitServer()
    server.errors = []
    runtime.logger = logger  # type: ignore[assignment]
    runtime.server = server  # type: ignore[assignment]
    runtime.associator = FrameAssociator()
    runtime._associated_depth_logged = OrderedDict()
    runtime._associated_confidence_logged = OrderedDict()
    runtime._association_epochs = {}
    runtime._latency_lock = threading.Lock()
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 0
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._oldest_pending_receive_monotonic = None
    runtime._logging_queue = DisposableEventQueue(capacity=2)
    runtime._logging_failed_events = 0
    runtime._stop_event = threading.Event()
    first: ImuSampleEvent = ImuSampleEvent(
        node_id="phone", stream_id=IMU_MOTION, session_id="session",
        stream_epoch=1, sequence=1, capture_id=1, source_timestamp_ns=1,
        clock_domain_id="clock", receive_monotonic=1.0,
        admission_camera=ARKIT_CAMERA, control_generation=1,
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
    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    runtime._latency_lock = threading.Lock()
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 0
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._oldest_pending_receive_monotonic = None

    runtime._track_receive(4.0)
    runtime._track_receive(5.0)

    assert runtime._oldest_pending_receive_monotonic == 4.0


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

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    runtime.logger = SlowLogger()  # type: ignore[assignment]
    runtime.server = ArkitServer()  # type: ignore[assignment]
    runtime.associator = FrameAssociator()
    runtime._associated_depth_logged = OrderedDict()
    runtime._associated_confidence_logged = OrderedDict()
    runtime._association_epochs = {}
    runtime._latency_lock = threading.Lock()
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = 0
    runtime._logging_in_flight = 0
    runtime._logging_rotating = False
    runtime._oldest_pending_receive_monotonic = None
    runtime._logging_queue = DisposableEventQueue(capacity=1024)
    runtime._stop_event = threading.Event()
    runtime._logging_failed_events = 0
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

    class FakeChildProcess(subprocess.Popen[bytes]):
        def __init__(self) -> None:
            self.terminated: bool = False

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            assert timeout == 5.0
            calls.append("unregister")
            return -15

    class FakeServer:
        async def stop(self) -> None:
            calls.append("server-stop")

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    child: FakeChildProcess = FakeChildProcess()
    runtime.advertiser = app_module.ServiceAdvertiser(port=59999)
    runtime.advertiser._process = child  # type: ignore[assignment]
    runtime.server = FakeServer()  # type: ignore[assignment]
    runtime.loop = asyncio.new_event_loop()
    runtime._stop_event = threading.Event()
    runtime._close_condition = threading.Condition()
    runtime._closing = False
    runtime._closed = False
    runtime._worker_threads = []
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

    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    runtime.advertiser = BlockingAdvertiser()  # type: ignore[assignment]
    runtime.server = FakeServer()  # type: ignore[assignment]
    runtime.loop = asyncio.new_event_loop()
    runtime._stop_event = threading.Event()
    runtime._close_condition = threading.Condition()
    runtime._closing = False
    runtime._closed = False
    runtime._worker_threads = []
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
        def __init__(self, auto_start: bool = False) -> None:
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
        def __init__(self, auto_start: bool = False) -> None:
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
        def __init__(self, auto_start: bool = False) -> None:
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
        def __init__(self, auto_start: bool = False) -> None:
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
        def __init__(self, auto_start: bool = False) -> None:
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
        def __init__(self, auto_start: bool = False) -> None:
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
