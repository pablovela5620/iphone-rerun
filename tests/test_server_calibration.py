"""Calibration control-stream behavior for the coordinator server."""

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
async def test_calibration_control_message_updates_health_and_sink(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A valid rig report reaches typed health and the calibration sink."""
    events: list[CalibrationEvent] = []
    coordinator._on_calibration = events.append
    async with live_control(coordinator_stub, camera="rear-dual", stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE), writable=True) as call:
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
        await call.write(control_pb2.NodeMessage(calibration=calibration_report(
            session_id=coordinator.session_id,
            stream_epoch=3,
            parent_stream_id=VIDEO_WIDE,
            parent_from_camera=transform,
        )))
        await asyncio.sleep(0.01)

        health = coordinator.health.nodes["phone-1"]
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
        assert coordinator.health.nodes["phone-1"].calibrations == {}
        await call.write(control_pb2.NodeMessage(calibration=calibration_report(
            session_id=coordinator.session_id,
            stream_epoch=3,
            cameras=[calibration_pb2.CameraCalibration(stream_id=VIDEO_ULTRAWIDE)],
        )))
        await asyncio.sleep(0.01)
        assert coordinator.health.nodes["phone-1"].calibrations == {}


@pytest.mark.anyio
async def test_present_malformed_calibration_matrix_is_rejected_with_reason(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A present extrinsic must contain exactly one complete 4x4 matrix."""
    events: list[CalibrationEvent] = []
    coordinator._on_calibration = events.append
    async with live_control(
        coordinator_stub,
        camera="rear-dual",
        stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
        writable=True,
    ) as call:
        assert (await call.read()).WhichOneof("msg") == "command"
        await call.write(control_pb2.NodeMessage(calibration=calibration_report(
            session_id=coordinator.session_id,
            parent_from_camera=calibration_pb2.Mat4(values=[0.0] * 15),
        )))
        await asyncio.sleep(0.01)

    assert events == []
    assert VIDEO_ULTRAWIDE not in coordinator.health.nodes["phone-1"].calibrations
    assert coordinator.health.nodes["phone-1"].observed_drops == 1
    assert coordinator.health.nodes["phone-1"].last_error == (
        "calibration video/ultrawide parent_from_camera must contain exactly 16 values"
    )


@pytest.mark.anyio
async def test_absent_calibration_matrix_with_parent_is_accepted_as_no_extrinsic(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A device may identify the parent stream without vouching for a matrix."""
    events: list[CalibrationEvent] = []
    coordinator._on_calibration = events.append
    async with live_control(
        coordinator_stub,
        camera="rear-dual",
        stream_ids=(VIDEO_WIDE, VIDEO_ULTRAWIDE),
        writable=True,
    ) as call:
        assert (await call.read()).WhichOneof("msg") == "command"
        report: calibration_pb2.CalibrationReport = calibration_report(
            session_id=coordinator.session_id,
            parent_stream_id=VIDEO_WIDE,
            parent_from_camera=(),
        )
        assert not report.cameras[0].HasField("parent_from_camera")
        await call.write(control_pb2.NodeMessage(calibration=report))
        await asyncio.sleep(0.01)

    assert len(events) == 1
    assert events[0].parent_stream_id == VIDEO_WIDE
    assert events[0].parent_from_camera == ()
    assert coordinator.health.nodes["phone-1"].calibrations[VIDEO_ULTRAWIDE].parent_from_camera == ()


@pytest.mark.anyio
async def test_dual_lidar_calibration_entry_reaches_health_and_sink(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """A supported dual LiDAR calibration uses the existing report pipeline."""
    events: list[CalibrationEvent] = []
    coordinator._on_calibration = events.append
    async with live_control(coordinator_stub, camera="rear-dual", stream_ids=(DEPTH_LIDAR,), writable=True) as call:
        assert (await call.read()).WhichOneof("msg") == "command"
        await call.write(control_pb2.NodeMessage(calibration=calibration_report(
            session_id=coordinator.session_id,
            stream_id=DEPTH_LIDAR,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=1000.0,
                fy=900.0,
                cx=731.25,
                cy=411.5,
                width=1600,
                height=1200,
            ),
            parent_stream_id="",
            parent_from_camera=(),
            calibration_id=3,
        )))
        await asyncio.sleep(0.01)

        calibration = coordinator.health.nodes["phone-1"].calibrations[DEPTH_LIDAR]
        assert (calibration.width, calibration.height) == (1600, 1200)
        assert [event.stream_id for event in events] == [DEPTH_LIDAR]


@pytest.mark.anyio
async def test_calibration_ahead_of_first_status_is_accepted(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """The report rides the control stream right after the start ack, so it
    can beat the first status/sample that teaches health the new epoch."""
    events: list[CalibrationEvent] = []
    coordinator._on_calibration = events.append
    async with live_control(coordinator_stub, camera="rear-dual", stream_ids=(VIDEO_WIDE,), writable=True) as call:
        assert (await call.read()).WhichOneof("msg") == "command"
        # No status yet: health still holds the hello-reset epoch 0.
        await call.write(control_pb2.NodeMessage(calibration=calibration_report(
            session_id=coordinator.session_id,
            stream_epoch=17,
            stream_id=VIDEO_WIDE,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=855.0, fy=855.0, cx=640.0, cy=360.0, width=1280, height=720,
            ),
            parent_stream_id="",
            parent_from_camera=(),
            calibration_id=0,
        )))
        await asyncio.sleep(0.01)

        assert len(events) == 1
        assert coordinator.health.nodes["phone-1"].calibrations[VIDEO_WIDE].stream_epoch == 17
        await call.write(control_pb2.NodeMessage(status=control_pb2.NodeStatus(
            state=control_pb2.NODE_STATE_STREAMING,
            stream_epoch=17,
        )))
        await asyncio.sleep(0.01)
        assert coordinator.health.nodes["phone-1"].calibrations[VIDEO_WIDE].stream_epoch == 17


@pytest.mark.anyio
async def test_calibration_ahead_of_first_video_sample_is_retained(
    coordinator: CoordinatorServer,
    coordinator_stub: service_pb2_grpc.CoordinatorServiceStub,
) -> None:
    """The first matching video sample promotes, rather than erases, calibration."""
    async with live_control(coordinator_stub, camera="rear-dual", stream_ids=(VIDEO_WIDE,), writable=True) as call:
        assert (await call.read()).WhichOneof("msg") == "command"
        await call.write(control_pb2.NodeMessage(calibration=calibration_report(
            session_id=coordinator.session_id,
            stream_epoch=17,
            stream_id=VIDEO_WIDE,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=855.0, fy=855.0, cx=640.0, cy=360.0, width=1280, height=720,
            ),
            parent_stream_id="",
            parent_from_camera=(),
            calibration_id=0,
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
        assert coordinator.health.nodes["phone-1"].calibrations[VIDEO_WIDE].stream_epoch == 17
