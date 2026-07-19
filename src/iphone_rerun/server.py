"""Async gRPC coordinator lifecycle and service wiring."""

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import aclosing
from pathlib import Path
from threading import Lock
from typing import Any, Final
from uuid import uuid4

import grpc

from iphone_rerun.association import AssociationStats
from iphone_rerun.capture_session import CaptureController
from iphone_rerun.clock_map import ClockRegistry
from iphone_rerun.control_session import ControlSession
from iphone_rerun.data_streams import DataStreams
from iphone_rerun.health_store import HealthStore
from iphone_rerun.node_health import CoordinatorHealth
from iphone_rerun.node_registry import NodeConnection, NodeRegistry
from iphone_rerun.samples import (
    CalibrationEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.streams import CameraMode
from iphone_rerun.sync_report_writer import SyncReportWriter
from iphone_rerun.transfer_server import TransferServicer
from iphone_rerun.v1 import (
    control_pb2,
    depth_pb2,
    imu_pb2,
    pose_pb2,
    service_pb2_grpc,
    transfer_pb2_grpc,
    video_pb2,
)


DEFAULT_COORDINATOR_PORT: Final[int] = 50051


class CoordinatorServer(service_pb2_grpc.CoordinatorServiceServicer):
    """V6 coordinator service and process-lifetime component wiring."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_COORDINATOR_PORT,
        on_sample: Callable[[VideoSampleEvent], None] | None = None,
        on_pose: Callable[[PoseSampleEvent], None] | None = None,
        on_imu: Callable[[ImuSampleEvent], None] | None = None,
        on_depth: Callable[[DepthSampleEvent], None] | None = None,
        on_confidence: Callable[[ConfidenceSampleEvent], None] | None = None,
        on_calibration: Callable[[CalibrationEvent], None] | None = None,
        on_capture_start: Callable[[Sequence[CameraMode | str]], bool] | None = None,
        auto_start: bool = False,
        transfer_root: Path = Path("coordinator-recordings"),
        clock_registry: ClockRegistry | None = None,
        enable_depth: bool = True,
    ) -> None:
        """Configure an unstarted coordinator and its single-owner components."""
        self._host: str = host
        self._requested_port: int = port
        self._bound_port: int | None = None
        self._server: grpc.aio.Server | None = None
        self.auto_start: bool = auto_start
        self.session_id: str = uuid4().hex
        self.clock_registry: ClockRegistry = clock_registry or ClockRegistry()
        shared_lock = Lock()
        self.health_store: HealthStore = HealthStore(self.session_id, shared_lock)
        self.node_registry: NodeRegistry = NodeRegistry(
            lock=shared_lock,
            on_register=lambda _connection: None,
            on_disconnect=self.health_store.disconnect_locked,
        )
        self.health_store.attach_registry(self.node_registry)
        self.capture_session: CaptureController = CaptureController(
            session_id=self.session_id,
            lock=shared_lock,
            registry=self.node_registry,
            health=self.health_store,
            on_prepare=on_capture_start or (lambda _cameras: True),
            writer=SyncReportWriter(transfer_root / "accepted"),
        )
        self.health_store.attach_capture_hooks(
            status_locked=self.capture_session.status_locked,
            adopt_node_locked=self.capture_session.adopt_node_locked,
            note_recording_locked=self.capture_session.note_recording_locked,
            note_estimate_locked=self.capture_session.note_estimate_locked,
        )
        self.data_streams: DataStreams = DataStreams(
            session_id=self.session_id,
            registry=self.node_registry,
            health=self.health_store,
            observation_root=transfer_root / "observations",
            on_sample=on_sample or (lambda _event: None),
            on_pose=on_pose or (lambda _event: None),
            on_imu=on_imu or (lambda _event: None),
            on_depth=on_depth or (lambda _event: None),
            on_confidence=on_confidence or (lambda _event: None),
        )
        self.control_session: ControlSession = ControlSession(
            session_id=self.session_id,
            registry=self.node_registry,
            health=self.health_store,
            capture=self.capture_session,
            data_streams=self.data_streams,
            clock_registry=self.clock_registry,
            auto_start=lambda: self.auto_start,
            on_calibration=on_calibration or (lambda _event: None),
            enable_depth=enable_depth,
        )
        self.node_registry.on_register = self.control_session.register_health_locked
        self.transfer: TransferServicer = TransferServicer(
            transfer_root,
            on_error=self.health_store.record_node_error,
        )

    @property
    def port(self) -> int:
        """Return the bound listener port."""
        if self._bound_port is None:
            raise RuntimeError("coordinator server is not started")
        return self._bound_port

    @property
    def health(self) -> CoordinatorHealth:
        """Return one detached atomic coordinator health snapshot."""
        return self.health_store.snapshot()

    @property
    def on_calibration(self) -> Callable[[CalibrationEvent], None]:
        """Return the current calibration event callback."""
        return self.control_session.on_calibration

    @on_calibration.setter
    def on_calibration(self, callback: Callable[[CalibrationEvent], None]) -> None:
        self.control_session.on_calibration = callback

    def camera_for(self, node_id: str) -> CameraMode | str:
        """Return one node's advertised capture source."""
        return self.health_store.camera_for(node_id)

    def supports_stream(self, node_id: str, stream_id: str) -> bool:
        """Return whether one node truthfully advertises a stream."""
        return self.health_store.supports_stream(node_id, stream_id)

    def record_association_stats(self, stats: AssociationStats) -> None:
        self.health_store.record_association_stats(stats)

    def record_logging_drops(self, dropped_events: int) -> None:
        self.health_store.record_logging_drops(dropped_events)

    def record_logging_error(self, message: str) -> None:
        self.health_store.record_logging_error(message)

    async def start(self) -> None:
        """Start accepting gRPC connections."""
        if self._server is not None:
            raise RuntimeError("coordinator server is already started")
        server: grpc.aio.Server = grpc.aio.server()
        service_pb2_grpc.add_CoordinatorServiceServicer_to_server(self, server)
        transfer_pb2_grpc.add_TransferServiceServicer_to_server(self.transfer, server)
        bound_port: int = server.add_insecure_port(f"{self._host}:{self._requested_port}")
        if bound_port == 0:
            raise RuntimeError("failed to bind coordinator server")
        await server.start()
        self._server = server
        self._bound_port = bound_port

    async def stop(self) -> None:
        """Write active artifacts, stop RPCs, and publish disconnect snapshots."""
        await self.capture_session.write_active_report()
        server: grpc.aio.Server | None = self._server
        self._server = None
        self._bound_port = None
        if server is not None:
            await server.stop(grace=0.0)
        self.node_registry.mark_all_disconnected()

    async def start_capture(self) -> str:
        return await self.capture_session.start()

    async def stop_capture(self) -> str:
        return await self.capture_session.stop()

    async def request_configuration(self, streams: dict[str, bool]) -> str:
        return await self.control_session.request_configuration(streams)

    async def request_delete_recordings(self, node_id: str | None = None) -> str:
        return await self.control_session.request_delete_recordings(node_id)

    async def send_time_ping(self, node_id: str | None = None) -> str:
        return await self.control_session.send_time_ping(node_id)

    def register_node(self, connection: NodeConnection) -> str:
        return self.control_session.register_node(connection)

    async def Control(
        self,
        request_iterator: AsyncIterator[control_pb2.NodeMessage],
        context: Any,
    ) -> AsyncIterator[control_pb2.CoordinatorMessage]:
        async with aclosing(self.control_session.control(request_iterator, context)) as responses:
            async for response in responses:
                yield response

    async def StreamVideo(
        self,
        request_iterator: AsyncIterator[video_pb2.VideoSample],
        context: Any,
    ) -> video_pb2.VideoStreamSummary:
        return await self.data_streams.stream_video(request_iterator, context)

    async def StreamPoses(
        self,
        request_iterator: AsyncIterator[pose_pb2.PoseSample],
        context: Any,
    ) -> pose_pb2.PoseStreamSummary:
        return await self.data_streams.stream_poses(request_iterator, context)

    async def StreamImu(
        self,
        request_iterator: AsyncIterator[imu_pb2.ImuSample],
        context: Any,
    ) -> imu_pb2.ImuStreamSummary:
        return await self.data_streams.stream_imu(request_iterator, context)

    async def StreamDepth(
        self,
        request_iterator: AsyncIterator[depth_pb2.DepthSample],
        context: Any,
    ) -> depth_pb2.DepthStreamSummary:
        return await self.data_streams.stream_depth(request_iterator, context)

    async def StreamConfidence(
        self,
        request_iterator: AsyncIterator[depth_pb2.ConfidenceSample],
        context: Any,
    ) -> depth_pb2.ConfidenceStreamSummary:
        return await self.data_streams.stream_confidence(request_iterator, context)
