"""Camera-mode and capability admission behavior for the coordinator server."""

import asyncio
import math
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

import grpc
import pytest

from iphone_rerun.association import FrameAssociator
from iphone_rerun.app import CoordinatorRuntime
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
    FakeVideoLogger,
    PeerContext,
    calibration_report,
    live_control,
    pose_sample,
    sample_identity,
    video_sample,
    make_runtime,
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
async def test_dual_motion_pose_is_admitted_without_intrinsics(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Dual mode admits its advertised orientation-only CoreMotion stream."""
    events: list[PoseSampleEvent] = []
    coordinator.data_streams.on_pose = events.append

    async def samples() -> AsyncIterator[pose_pb2.PoseSample]:
        sample: pose_pb2.PoseSample = pose_sample(
            coordinator.session_id,
            stream_id=POSE_MOTION,
        )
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
        "oneof_unset",
        "motion_wrong_variant",
        "motion_zero_quaternion",
        "motion_nonfinite_quaternion",
        "arkit_wrong_variant",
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
    is_motion: bool = invalid_case.startswith("motion_") or invalid_case == "oneof_unset"
    stream_id: str = POSE_MOTION if is_motion else POSE_ARKIT
    camera: str = "rear-dual" if is_motion else "arkit-rgb"
    sample: pose_pb2.PoseSample = pose_sample(coordinator.session_id, stream_id=stream_id)
    if invalid_case == "oneof_unset":
        sample.ClearField("pose")
    elif invalid_case == "motion_wrong_variant":
        sample.world.CopyFrom(pose_pb2.WorldPose(quaternion_w=1.0))
    elif invalid_case == "motion_zero_quaternion":
        sample.attitude.ClearField("quaternion_y")
        sample.attitude.ClearField("quaternion_w")
    elif invalid_case == "motion_nonfinite_quaternion":
        sample.attitude.quaternion_x = math.nan
    elif invalid_case == "arkit_wrong_variant":
        sample.attitude.CopyFrom(pose_pb2.DeviceAttitude(quaternion_w=1.0))
    elif invalid_case == "arkit_missing_intrinsics":
        sample.world.ClearField("intrinsics")
    elif invalid_case == "arkit_invalid_intrinsics":
        sample.world.intrinsics.fx = math.inf
    elif invalid_case == "arkit_invalid_resolution":
        sample.world.intrinsics.width = 0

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
    coordinator.data_streams.on_pose = events.append

    async def samples() -> AsyncIterator[pose_pb2.PoseSample]:
        sample: pose_pb2.PoseSample = pose_sample(coordinator.session_id, stream_id=stream_id)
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
    coordinator.data_streams.on_sample = events.append

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        yield video_sample("old-session")

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    assert summary.received_count == 0
    assert events == []
    assert coordinator.health.nodes["phone-1"].observed_drops == 1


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
    assert coordinator.health.nodes["phone-1"].observed_drops == 1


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
    assert coordinator.health.nodes["phone-1"].streams[VIDEO_WIDE].sample_count == 1
    assert coordinator.health.nodes["phone-1"].streams[VIDEO_ULTRAWIDE].sample_count == 1
    assert coordinator.health.nodes["phone-1"].observed_drops == 1


@pytest.mark.anyio
async def test_v3_multimodal_streams_use_shared_identity_admission(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """IMU, depth, and confidence reject replayed identities like video and pose."""
    imu_events: list[ImuSampleEvent] = []
    depth_events: list[DepthSampleEvent] = []
    confidence_events: list[ConfidenceSampleEvent] = []
    coordinator.data_streams.on_imu = imu_events.append
    coordinator.data_streams.on_depth = depth_events.append
    coordinator.data_streams.on_confidence = confidence_events.append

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
    assert coordinator.health.nodes["phone-1"].streams[IMU_MOTION].observed_drops == 2


@pytest.mark.anyio
async def test_dual_lidar_depth_is_admitted_only_for_rear_dual_capability(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Advertised AVFoundation LiDAR depth is valid only in dual mode."""
    depth_events: list[DepthSampleEvent] = []
    coordinator.data_streams.on_depth = depth_events.append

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
    coordinator.data_streams.on_depth = depth_events.append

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

    async with live_control(coordinator_stub, camera="vendor-camera"):
        pose: pose_pb2.PoseStreamSummary = await coordinator_stub.StreamPoses(pose_samples())
        depth: depth_pb2.DepthStreamSummary = await coordinator_stub.StreamDepth(depth_samples())
    assert pose.received_count == 0
    assert depth.received_count == 0


@pytest.mark.anyio
async def test_unknown_camera_auto_start_admits_and_logs_advertised_video(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A legacy camera string starts capture and reaches live video logging."""

    class LegacyCameraLogger(FakeVideoLogger):
        def __init__(self) -> None:
            super().__init__()
            self.rotation_cameras: list[CameraMode | str] = []

        def rotate_recording(self, cameras: list[CameraMode | str]) -> str:
            self.rotation_cameras.extend(cameras)
            self.recording_id = "legacy-recording"
            return self.recording_id

    logger: LegacyCameraLogger = LegacyCameraLogger()
    runtime: CoordinatorRuntime = make_runtime(logger=logger, server=coordinator)
    coordinator.capture_session.on_prepare = runtime._rotate_recording
    coordinator.data_streams.on_sample = runtime._on_video

    async with live_control(
        coordinator_stub,
        camera="vendor-camera",
        video_stream_id="video/vendor-camera",
    ) as control:
        command: control_pb2.CoordinatorMessage = await control.read()
        assert command.command.type == control_pb2.COMMAND_TYPE_START

        async def samples() -> AsyncIterator[video_pb2.VideoSample]:
            yield video_sample(
                coordinator.session_id,
                stream_id="video/vendor-camera",
            )

        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())

    envelope = runtime._logging_queue.get(timeout=0.0)
    assert envelope is not None
    runtime._log_event(envelope)

    assert summary.received_count == 1
    assert logger.rotation_cameras == ["vendor-camera"]
    assert logger.video_cameras == ["vendor-camera"]
    assert runtime._logging_failed_events == 0


@pytest.mark.anyio
async def test_rpc_type_and_active_node_are_bound_before_capability_admission(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Claimed advertised IDs cannot cross RPC types or active node identity."""
    depth_events: list[DepthSampleEvent] = []
    video_events: list[VideoSampleEvent] = []
    coordinator.data_streams.on_depth = depth_events.append
    coordinator.data_streams.on_sample = video_events.append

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
        with pytest.raises(grpc.aio.AioRpcError) as raised:
            await coordinator_stub.StreamVideo(wrong_video_node())

    assert depth_summary.received_count == 0
    assert raised.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert depth_events == []
    assert video_events == []
    assert coordinator.health.nodes["phone-1"].observed_drops == 1


@pytest.mark.anyio
async def test_png_depth_crosses_grpc_without_reencoding(coordinator, coordinator_stub) -> None:
    """Valid 16-bit PNG reaches the viewer event unchanged; malformed PNG is rejected."""
    from io import BytesIO
    import numpy as np
    from PIL import Image

    image = Image.fromarray(np.array([[0, 1, 1000, 65535]], dtype=np.uint16))
    output: BytesIO = BytesIO()
    image.save(output, format="PNG")
    png: bytes = output.getvalue()
    events: list[DepthSampleEvent] = []
    coordinator.data_streams.on_depth = events.append

    async def samples() -> AsyncIterator[depth_pb2.DepthSample]:
        for sequence, payload in ((1, png), (2, png[:20])):
            yield depth_pb2.DepthSample(
                identity=sample_identity(coordinator.session_id, DEPTH_ARKIT, sequence),
                width=4, height=1, row_stride_bytes=8, unit_scale=0.001,
                encoding=depth_pb2.DEPTH_ENCODING_PNG_UINT16_MILLIMETERS, data=payload,
            )

    async with live_control(coordinator_stub, camera="arkit-rgb"):
        with pytest.raises(grpc.aio.AioRpcError) as error:
            await coordinator_stub.StreamDepth(samples())
        assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert len(events) == 1
    assert events[0].data == png
    assert events[0].encoding == depth_pb2.DEPTH_ENCODING_PNG_UINT16_MILLIMETERS
