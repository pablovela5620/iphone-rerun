"""Epoch, timestamp, sequence, and capture ordering behavior."""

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
    coordinator.data_streams.on_sample = events.append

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
    assert coordinator.health.nodes["phone-1"].observed_drops == 1


@pytest.mark.anyio
async def test_reboot_timestamp_reset_is_accepted_after_new_hello(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A node reboot restarts mach_absolute near zero; a fresh hello must
    reset the source-timestamp high-water or every post-reboot sample would
    be dropped as a regression."""
    events: list[VideoSampleEvent] = []
    coordinator.data_streams.on_sample = events.append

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
    coordinator.data_streams.on_pose = events.append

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
    assert coordinator.health.nodes["phone-1"].streams[POSE_ARKIT].observed_drops == 2


@pytest.mark.anyio
async def test_zero_and_duplicate_sequences_are_dropped_and_counted(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Invalid and non-advancing sequence numbers never reach consumers."""
    events: list[VideoSampleEvent] = []
    coordinator.data_streams.on_sample = events.append

    async def samples() -> AsyncIterator[video_pb2.VideoSample]:
        for sequence in (0, 1, 1, 2):
            yield video_sample(coordinator.session_id, sequence=sequence)

    async with live_control(coordinator_stub):
        summary: video_pb2.VideoStreamSummary = await coordinator_stub.StreamVideo(samples())
    assert summary.received_count == 2
    assert [event.sequence for event in events] == [1, 2]
    assert coordinator.health.nodes["phone-1"].observed_drops == 2


@pytest.mark.anyio
async def test_capture_ids_must_be_nonzero_and_increase_per_stream_epoch(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """Invalid capture ids are dropped and counted like bad sequences."""
    videos: list[VideoSampleEvent] = []
    poses: list[PoseSampleEvent] = []
    coordinator.data_streams.on_sample = videos.append
    coordinator.data_streams.on_pose = poses.append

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
    assert coordinator.health.nodes["phone-1"].observed_drops == 3
