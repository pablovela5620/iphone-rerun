"""Shared builders and protocol fakes for the Python test suite."""

import asyncio
import subprocess
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Lock
from types import SimpleNamespace
from typing import Any, TypedDict

from iphone_rerun.alignment import AlignmentCoordinator
from iphone_rerun.app import CoordinatorRuntime
from iphone_rerun.association import FrameAssociator
from iphone_rerun.logging_queue import DisposableEventQueue
from iphone_rerun.rerun_stream import VideoLogger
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
    POSE_MOTION,
    VIDEO_ULTRAWIDE,
)
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples
from iphone_rerun.v1 import (
    calibration_pb2,
    capability_pb2,
    common_pb2,
    control_pb2,
    pose_pb2,
    service_pb2_grpc,
    video_pb2,
)

RIG_TRANSFORM: tuple[float, ...] = (
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    -0.014, 0.0, 0.0, 1.0,
)


class SampleCommon(TypedDict):
    """Shared typed identity fields for multimodal logger tests."""

    node_id: str
    session_id: str
    stream_epoch: int
    sequence: int
    capture_id: int
    source_timestamp_ns: int
    clock_domain_id: str
    receive_monotonic: float


class PeerContext:
    """Minimal valid gRPC context for direct service-stream scheduling tests."""

    def __init__(self, peer: str) -> None:
        self._peer: str = peer

    def peer(self) -> str:
        """Return this synthetic transport's peer identity."""
        return self._peer


class FakePopen(subprocess.Popen[bytes]):
    """Small inspectable stand-in for the subprocess contract used in tests."""

    _next_pid: int = 10_000

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.returncode: int | None = None
        self.terminated: bool = False
        self.exited: threading.Event = threading.Event()
        self.pid: int = FakePopen._next_pid
        FakePopen._next_pid += 1

    def poll(self) -> int | None:
        """Return the synthetic process status."""
        return self.returncode

    def terminate(self) -> None:
        """Terminate the synthetic process."""
        self.terminated = True
        self.returncode = -15
        self.exited.set()

    def kill(self) -> None:
        """Kill the synthetic process."""
        self.returncode = -9
        self.exited.set()

    def wait(self, timeout: float | None = None) -> int:
        """Wait for termination using the production timeout contract."""
        if timeout is not None:
            assert timeout == 5.0
        if self.returncode is None:
            self.exited.wait(timeout=timeout)
        return self.returncode or 0

    def crash(self) -> None:
        """Simulate an unexpected child exit."""
        self.returncode = 1
        self.exited.set()


class FakeVideoLogger:
    """Canonical inspectable fake for the public video logger protocol."""

    def __init__(self) -> None:
        self.recording_id: str = "recording-test"
        self.events: list[Any] = []
        self.depth_calls: list[bool] = []
        self.confidence_calls: list[bool] = []
        self.video_cameras: list[str | CameraMode] = []
        self.pose_calls: int = 0

    def log_video(self, event: VideoSampleEvent, *, camera: str | CameraMode) -> None:
        """Record a video event and its immutable admission camera."""
        self.events.append((event, camera))
        self.video_cameras.append(camera)

    def log_pose(self, event: PoseSampleEvent) -> None:
        """Record one pose."""
        self.events.append(event)
        self.pose_calls += 1

    def log_imu(self, event: ImuSampleEvent) -> None:
        """Record one IMU sample."""
        self.events.append(event)

    def on_calibration(self, event: CalibrationEvent) -> None:
        """Record one calibration."""
        self.events.append(event)

    def log_arkit_depth(self, event: DepthSampleEvent, pose: ArkitPoseEvent | None) -> None:
        """Record one ARKit depth sample and whether it was posed."""
        associated: bool = pose is not None
        self.events.append((event, associated))
        self.depth_calls.append(associated)

    def log_lidar_depth(self, event: DepthSampleEvent) -> None:
        """Record one LiDAR depth sample."""
        self.events.append((event, True))
        self.depth_calls.append(False)

    def log_depth_pinhole(self, _event: DepthSampleEvent, _pose: ArkitPoseEvent) -> None:
        """Accept a delayed low-resolution pinhole backfill."""

    def log_confidence(
        self,
        event: ConfidenceSampleEvent,
        *,
        associated_with_depth: bool,
    ) -> None:
        """Record one confidence sample and its association decision."""
        self.events.append((event, associated_with_depth))
        self.confidence_calls.append(associated_with_depth)


class FakeAlignmentCoordinator(AlignmentCoordinator):
    """No-thread alignment owner for partial runtime lifecycle tests."""

    def __init__(self) -> None:
        self._test_capture_id: str | None = None

    @property
    def capture_id(self) -> str | None:
        return self._test_capture_id

    def start_capture(self, capture_id: str) -> None:
        self._test_capture_id = capture_id

    def observe_pose(self, _pose: ArkitPoseEvent) -> None:
        pass

    def observe_calibration(self, _calibration: CalibrationEvent) -> None:
        pass

    def offer_video(self, _sample: VideoSampleEvent, _mode: CameraMode | str) -> None:
        pass

    def wait_idle(self, timeout: float = 5.0) -> bool:
        del timeout
        return True

    def retire_generation(self) -> None:
        pass

    def persist(self) -> None:  # type: ignore[override]
        pass

    def close(self) -> None:
        pass


class FakeRecording:
    """Capture public Rerun log calls for component-level assertions."""

    def __init__(self) -> None:
        self.times: list[tuple[str, float]] = []
        self.logs: list[tuple[str, Any, bool]] = []
        self.blueprints: list[Any] = []

    def set_time(self, timeline: str, *, duration: float) -> None:
        """Record one timeline update."""
        self.times.append((timeline, duration))

    def log(self, entity_path: str, archetype: Any, *, static: bool = False) -> None:
        """Record one entity log call."""
        self.logs.append((entity_path, archetype, static))

    def send_blueprint(self, blueprint: Any) -> None:
        """Record one viewer layout send."""
        self.blueprints.append(blueprint)


class FakeBinaryStream:
    """Empty binary stream boundary for mapping-only tests."""

    def read(self, *, flush_timeout_sec: float = 2.0) -> bytes | None:
        """Return no serialized data."""
        assert flush_timeout_sec == 2.0
        return None


def fake_logger(trajectory_capacity: int = 2000) -> tuple[VideoLogger, FakeRecording]:
    """Build a logger using inspectable recording boundaries."""
    recording: FakeRecording = FakeRecording()
    logger: VideoLogger = VideoLogger(
        recording=recording,
        stream=FakeBinaryStream(),
        _lock=Lock(),
        application_id="iphone-rerun-test",
        _recording_id="fake-recording",
        trajectory_capacity=trajectory_capacity,
    )
    return logger, recording


def make_runtime(
    *,
    logger: Any | None = None,
    server: Any | None = None,
    logging_generation: int = 0,
    logging_in_flight: int = 0,
    queue_capacity: int = 1024,
    **overrides: Any,
) -> CoordinatorRuntime:
    """Build the partial coordinator runtime used by focused lifecycle tests."""
    runtime: CoordinatorRuntime = object.__new__(CoordinatorRuntime)
    runtime.alignment = FakeAlignmentCoordinator()
    runtime._alignment_capture_id = ""
    if logger is not None:
        runtime.logger = logger
    runtime.server = server if server is not None else SimpleNamespace()
    if "health" not in vars(runtime.server) and not hasattr(type(runtime.server), "health"):
        runtime.server.health = SimpleNamespace(  # type: ignore[attr-defined]
            capture=SimpleNamespace(capture_id="")
        )
    runtime.associator = FrameAssociator()
    runtime._associated_depth_logged = OrderedDict()
    runtime._associated_confidence_logged = OrderedDict()
    runtime._association_epochs = {}
    runtime._latency_lock = threading.Lock()
    runtime._logging_boundary = threading.Condition()
    runtime._logging_generation = logging_generation
    runtime._logging_in_flight = logging_in_flight
    runtime._logging_rotating = False
    runtime._oldest_pending_receive_monotonic = None
    runtime._logging_queue = DisposableEventQueue(capacity=queue_capacity)
    runtime._stop_event = threading.Event()
    runtime._logging_failed_events = 0
    for name, value in overrides.items():
        setattr(runtime, name, value)
    return runtime


def calibration_event(**overrides: Any) -> CalibrationEvent:
    """Build a canonical dual-camera calibration domain event."""
    values: dict[str, Any] = {
        "node_id": "phone-1",
        "session_id": "session",
        "stream_epoch": 1,
        "stream_id": VIDEO_ULTRAWIDE,
        "intrinsics_fx_fy_cx_cy": (494.3, 494.0, 640.0, 360.0),
        "resolution_wh": (1280, 720),
        "parent_stream_id": "video/wide",
        "parent_from_camera": RIG_TRANSFORM,
        "calibration_id": 7,
    }
    values.update(overrides)
    return CalibrationEvent(**values)


def calibration_report(**overrides: Any) -> calibration_pb2.CalibrationReport:
    """Build a canonical protobuf calibration report with one camera."""
    report_keys: set[str] = {"node_id", "session_id", "stream_epoch", "cameras"}
    report_values: dict[str, Any] = {
        "node_id": "phone-1",
        "session_id": "session",
        "stream_epoch": 1,
    }
    camera_values: dict[str, Any] = {
        "stream_id": VIDEO_ULTRAWIDE,
        "intrinsics": pose_pb2.CameraIntrinsics(
            fx=494.3,
            fy=494.0,
            cx=640.0,
            cy=360.0,
            width=1280,
            height=720,
        ),
        "parent_stream_id": "video/wide",
        "parent_from_camera": calibration_pb2.Mat4(values=RIG_TRANSFORM),
        "calibration_id": 7,
    }
    for name, value in overrides.items():
        if name == "parent_from_camera" and not isinstance(value, calibration_pb2.Mat4):
            value = calibration_pb2.Mat4(values=value) if value else None
        (report_values if name in report_keys else camera_values)[name] = value
    if "cameras" not in report_values:
        report_values["cameras"] = [calibration_pb2.CameraCalibration(**camera_values)]
    return calibration_pb2.CalibrationReport(**report_values)


def event(sample: SyntheticSample, epoch: int, timestamp_ns: int) -> VideoSampleEvent:
    """Wrap generated bytes in the coordinator domain event."""
    return VideoSampleEvent(
        node_id="synthetic-cam",
        stream_id=VIDEO_ULTRAWIDE,
        session_id="session",
        stream_epoch=epoch,
        sequence=1,
        capture_id=1,
        source_timestamp_ns=timestamp_ns,
        clock_domain_id="python_monotonic",
        keyframe=sample.keyframe,
        codec_config_id=1,
        payload=sample.data,
        send_timestamp_ns=timestamp_ns + 1_000_000,
        receive_monotonic=1.0,
    )


def pose_event(
    *,
    epoch: int = 1,
    capture_id: int = 1,
    timestamp_ns: int = 10_000_000_000,
    translation: tuple[float, float, float] = (1.0, 2.0, 3.0),
    intrinsics: tuple[float, float, float, float] = (1500.0, 1500.0, 960.0, 540.0),
) -> ArkitPoseEvent:
    """Build a canonical ARKit pose domain event."""
    half_sqrt_two: float = 2**-0.5
    return ArkitPoseEvent(
        node_id="synthetic-cam",
        stream_id=POSE_ARKIT,
        session_id="session",
        stream_epoch=epoch,
        sequence=capture_id,
        capture_id=capture_id,
        source_timestamp_ns=timestamp_ns,
        clock_domain_id="mach_absolute",
        translation=translation,
        quaternion_xyzw=(0.0, half_sqrt_two, 0.0, half_sqrt_two),
        intrinsics_fx_fy_cx_cy=intrinsics,
        resolution_wh=(1920, 1080),
        receive_monotonic=1.0,
    )


def depth_event(
    *,
    stream_id: str = DEPTH_ARKIT,
    width: int = 256,
    height: int = 192,
    capture_id: int = 1,
    timestamp_ns: int = 10_000_000_000,
) -> DepthSampleEvent:
    """Build a canonical tightly packed ARKit depth event."""
    return DepthSampleEvent(
        node_id="synthetic-cam",
        stream_id=stream_id,
        session_id="session",
        stream_epoch=1,
        sequence=capture_id,
        capture_id=capture_id,
        source_timestamp_ns=timestamp_ns,
        clock_domain_id="mach_absolute",
        receive_monotonic=1.0,
        width=width,
        height=height,
        row_stride_bytes=width * 2,
        unit_scale=0.001,
        invalid_value=0,
        data=bytes(width * height * 2),
    )


def sample_identity(
    session_id: str,
    stream_id: str,
    sequence: int = 1,
    epoch: int = 1,
    capture_id: int | None = None,
) -> common_pb2.SampleIdentity:
    """Build a complete identity for a sensor stream."""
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
    identity: common_pb2.SampleIdentity = sample_identity(
        session_id,
        stream_id,
        sequence,
        epoch,
        capture_id,
    )
    identity.clock_domain_id = "test-clock"
    if source_timestamp_ns is not None:
        identity.source_timestamp_ns = source_timestamp_ns
    return video_pb2.VideoSample(
        identity=identity,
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
    identity: common_pb2.SampleIdentity = sample_identity(
        session_id, stream_id, sequence, epoch, capture_id
    )
    if stream_id == POSE_MOTION:
        return pose_pb2.PoseSample(
            identity=identity,
            attitude=pose_pb2.DeviceAttitude(
                quaternion_y=2**-0.5,
                quaternion_w=2**-0.5,
            ),
        )
    return pose_pb2.PoseSample(
        identity=identity,
        world=pose_pb2.WorldPose(
            translation_x=1.0,
            translation_y=2.0,
            translation_z=3.0,
            quaternion_y=2**-0.5,
            quaternion_w=2**-0.5,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=1500.0,
                fy=1500.0,
                cx=960.0,
                cy=540.0,
                width=1920,
                height=1080,
            ),
        ),
    )


@asynccontextmanager
async def live_control(
    stub: service_pb2_grpc.CoordinatorServiceStub,
    video_stream_id: str = VIDEO_ULTRAWIDE,
    video_stream_ids: tuple[str, ...] | None = None,
    camera: str = "rear",
    extra_stream_ids: tuple[str, ...] = (),
    stream_ids: tuple[str, ...] | None = None,
    writable: bool = False,
) -> AsyncIterator[Any]:
    """Keep one valid Control RPC alive and yield its live call."""
    finished: asyncio.Event = asyncio.Event()

    hello: control_pb2.NodeMessage = control_pb2.NodeMessage(
        hello=control_pb2.NodeHello(
            protocol_version=control_pb2.PROTOCOL_VERSION_6,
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
                        stream_ids
                        or (
                            *(video_stream_ids or (video_stream_id,)),
                            POSE_ARKIT,
                            IMU_MOTION,
                            DEPTH_ARKIT,
                            CONFIDENCE_ARKIT,
                            *extra_stream_ids,
                        )
                    )
                ]
            ),
        )
    )

    async def messages() -> AsyncIterator[control_pb2.NodeMessage]:
        yield hello
        await finished.wait()

    call: Any = stub.Control() if writable else stub.Control(messages())
    if writable:
        await call.write(hello)
    welcome: control_pb2.CoordinatorMessage = await call.read()
    assert welcome.WhichOneof("msg") == "welcome"
    try:
        yield call
    finally:
        finished.set()
        call.cancel()


def generate_test_h264_samples() -> list[SyntheticSample]:
    """Generate the suite's canonical short H.264 sample sequence."""
    return generate_h264_samples(width=160, height=96, fps=2, duration_seconds=0.5)
