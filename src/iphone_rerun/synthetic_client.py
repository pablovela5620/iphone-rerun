"""Synthetic V6 gRPC sensor node for lifecycle and soak testing."""

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any, Final
from uuid import uuid4

import grpc
import numpy as np
import tyro
from simplecv.camera_parameters import Intrinsics

from iphone_rerun.server import DEFAULT_COORDINATOR_PORT
from iphone_rerun.streams import (
    CameraMode,
    CONFIDENCE_ARKIT,
    DEPTH_ARKIT,
    IMU_MOTION,
    POSE_ARKIT,
    VIDEO_WIDE,
)
from iphone_rerun.depth import encode_depth_meters
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples, generate_synthetic_depth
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

NODE_ID: Final[str] = "synthetic-cam"
ALL_STREAMS: Final[tuple[str, ...]] = ("video", "pose", "imu", "depth", "confidence")


class SyntheticNode:
    """Importable synthetic sensor implementing the complete V6 lifecycle."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_COORDINATOR_PORT,
        loop_count: int = 1,
        fps: int = 30,
        reconnect: int = 0,
        samples: list[SyntheticSample] | None = None,
        streams: str = "video,pose,imu,depth,confidence",
        imu_rate: int = 100,
        node_id: str = NODE_ID,
        camera: CameraMode = CameraMode.ARKIT,
        intrinsics: Intrinsics | None = None,
        pose_translation: tuple[float, float, float] | None = None,
        pose_quaternion_xyzw: tuple[float, float, float, float] | None = None,
        video_start_delay_seconds: float = 0.0,
    ) -> None:
        """Configure an unstarted node.

        Args:
            host: Coordinator host.
            port: Coordinator gRPC port.
            loop_count: Number of generated-sequence repetitions per START.
            fps: Generation and send pacing rate.
            reconnect: Automatic disconnect/reconnect cycles after a completed send.
            samples: Optional pre-generated sequence for fast integration tests.
            streams: Comma-separated supported synthetic stream names.
            imu_rate: Synthetic IMU samples per second.
            node_id: Stable synthetic node identifier.
            camera: Capture mode advertised in the node hello.
            intrinsics: Exact synthetic video intrinsics for pose/calibration reports.
            pose_translation: Optional fixed ARKit VIO-world camera translation.
            pose_quaternion_xyzw: Optional fixed ARKit VIO-world camera rotation.
            video_start_delay_seconds: Delay allowing calibration/pose samples to
                arrive before the first video access unit.

        Raises:
            ValueError: If counts or frame rate are invalid.
        """
        if (
            loop_count <= 0
            or fps <= 0
            or reconnect < 0
            or imu_rate <= 0
            or video_start_delay_seconds < 0.0
        ):
            raise ValueError("loop_count and fps must be positive; reconnect must be nonnegative")
        if (pose_translation is None) != (pose_quaternion_xyzw is None):
            raise ValueError("fixed synthetic pose requires both translation and quaternion")
        if pose_quaternion_xyzw is not None:
            quaternion_norm: float = float(np.linalg.norm(pose_quaternion_xyzw))
            if not np.isfinite(quaternion_norm) or quaternion_norm == 0.0:
                raise ValueError("fixed synthetic pose quaternion must be finite and nonzero")
        self.host: str = host
        self.port: int = port
        self.loop_count: int = loop_count
        self.fps: int = fps
        self.reconnect: int = reconnect
        self.samples: list[SyntheticSample] = samples or generate_h264_samples(fps=fps)
        self.streams: set[str] = {stream.strip() for stream in streams.split(",") if stream.strip()}
        unknown_streams: set[str] = self.streams.difference(ALL_STREAMS)
        if unknown_streams:
            raise ValueError(f"unknown synthetic streams: {sorted(unknown_streams)}")
        self.imu_rate: int = imu_rate
        self.node_id: str = node_id
        self.camera: CameraMode = camera
        self.intrinsics: Intrinsics | None = intrinsics
        self.pose_translation: tuple[float, float, float] | None = pose_translation
        self.pose_quaternion_xyzw: tuple[float, float, float, float] | None = (
            pose_quaternion_xyzw
        )
        self.video_start_delay_seconds: float = video_start_delay_seconds
        self.enabled_streams: set[str] = set(self.streams)
        self.session_id: str = ""
        self.stream_epoch: int = 0
        self.sent_count: int = 0
        self.recording_id: str = ""
        self.ack_history: list[tuple[int, int, str]] = []
        self.max_active_senders: int = 0
        self._active_senders: int = 0
        self._sender_task: asyncio.Task[None] | None = None
        self._sender_tasks: dict[str, asyncio.Task[None]] = {}
        self._streaming: bool = False
        self._run_task: asyncio.Task[None] | None = None
        self._closing: asyncio.Event = asyncio.Event()
        self._ready: asyncio.Event = asyncio.Event()
        self._channel: grpc.aio.Channel | None = None
        self._request_queue: asyncio.Queue[control_pb2.NodeMessage | None] | None = None
        self._source_timestamp_base_ns: int = time.monotonic_ns()

    async def start(self) -> None:
        """Start the node in a background task."""
        if self._run_task is not None:
            raise RuntimeError("synthetic node is already started")
        self._run_task = asyncio.create_task(self.run())
        await self.wait_ready()

    async def wait_ready(self, timeout: float = 10.0) -> None:
        """Wait until a Welcome is received.

        Args:
            timeout: Maximum wait in seconds.
        """
        await asyncio.wait_for(self._ready.wait(), timeout=timeout)

    async def close(self) -> None:
        """Disconnect and stop every node task."""
        self._closing.set()
        await self._stop_sender()
        channel: grpc.aio.Channel | None = self._channel
        if channel is not None:
            await channel.close()
        run_task: asyncio.Task[None] | None = self._run_task
        if run_task is not None:
            await asyncio.gather(run_task, return_exceptions=True)
            self._run_task = None

    async def run(self) -> None:
        """Connect and remain available for coordinator commands."""
        connection_index: int = 0
        while not self._closing.is_set():
            self._ready.clear()
            try:
                await self._run_connection(connection_index)
            except (grpc.aio.AioRpcError, asyncio.CancelledError):
                if self._closing.is_set():
                    return
            connection_index += 1
            if connection_index > self.reconnect:
                await self._closing.wait()
                return

    async def _run_connection(self, connection_index: int) -> None:
        """Operate one gRPC channel and Control stream."""
        channel: grpc.aio.Channel = grpc.aio.insecure_channel(f"{self.host}:{self.port}")
        self._channel = channel
        request_queue: asyncio.Queue[control_pb2.NodeMessage | None] = asyncio.Queue()
        self._request_queue = request_queue
        await request_queue.put(
            control_pb2.NodeMessage(
                hello=control_pb2.NodeHello(
                    protocol_version=control_pb2.PROTOCOL_VERSION_6,
                    node_id=self.node_id,
                    model="synthetic",
                    camera=self.camera,
                    capabilities=capability_pb2.NodeCapabilities(
                        streams=[
                            capability_pb2.StreamCapability(
                                stream_id=self._protocol_stream_id(stream),
                                supported=stream in self.streams,
                                detail=("synthetic" if stream in self.streams else "disabled by --streams"),
                            )
                            for stream in ALL_STREAMS
                        ]
                    ),
                    recording=control_pb2.RecordingState(
                        recording_id=self.recording_id,
                        active=self._streaming,
                    ),
                )
            )
        )
        stub: service_pb2_grpc.CoordinatorServiceStub = service_pb2_grpc.CoordinatorServiceStub(channel)
        call: Any = stub.Control(self._control_requests(request_queue))
        try:
            async for response in call:
                response_type: str | None = response.WhichOneof("msg")
                if response_type == "welcome":
                    self.session_id = response.welcome.session_id
                    self._ready.set()
                    await self._send_status(control_pb2.NODE_STATE_READY)
                elif response_type == "command":
                    await self._handle_command(response.command, stub, connection_index)
                elif response_type == "configure":
                    await self._handle_configure(response.configure, stub, connection_index)
                elif response_type == "time_ping":
                    node_receive_ns: int = time.monotonic_ns()
                    await self._send_node_message(
                        control_pb2.NodeMessage(
                            time_pong=control_pb2.TimePong(
                                ping_id=response.time_ping.ping_id,
                                coordinator_send_ns=response.time_ping.coordinator_send_ns,
                                node_receive_ns=node_receive_ns,
                                node_send_ns=time.monotonic_ns(),
                            )
                        )
                    )
        finally:
            await self._stop_sender()
            await request_queue.put(None)
            await channel.close()
            if self._channel is channel:
                self._channel = None

    async def _control_requests(
        self, request_queue: asyncio.Queue[control_pb2.NodeMessage | None]
    ) -> AsyncIterator[control_pb2.NodeMessage]:
        """Yield reliable node messages to the Control RPC."""
        while True:
            message: control_pb2.NodeMessage | None = await request_queue.get()
            if message is None:
                return
            yield message

    async def _handle_command(
        self,
        command: control_pb2.Command,
        stub: service_pb2_grpc.CoordinatorServiceStub,
        connection_index: int,
    ) -> None:
        """Apply and acknowledge one idempotent coordinator command."""
        if command.type == control_pb2.COMMAND_TYPE_START:
            if not self._streaming:
                self.recording_id = uuid4().hex
                self.stream_epoch += 1
                self._source_timestamp_base_ns = time.monotonic_ns()
                self._streaming = True
                await self._send_status(control_pb2.NODE_STATE_STREAMING)
                await self._send_calibration()
                self._start_senders(stub, connection_index)
            applied_state: int = control_pb2.NODE_STATE_STREAMING
        elif command.type == control_pb2.COMMAND_TYPE_STOP:
            await self._stop_sender()
            applied_state = control_pb2.NODE_STATE_READY
        elif command.type == control_pb2.COMMAND_TYPE_DELETE_RECORDINGS:
            if not self._streaming:
                self.recording_id = ""
            applied_state = (
                control_pb2.NODE_STATE_STREAMING
                if self._streaming
                else control_pb2.NODE_STATE_READY
            )
        else:
            applied_state = control_pb2.NODE_STATE_ERROR
        self.ack_history.append((command.type, applied_state, command.command_id))
        await self._send_node_message(
            control_pb2.NodeMessage(
                ack=control_pb2.CommandAck(
                    command_id=command.command_id,
                    applied_state=applied_state,
                    error="" if applied_state != control_pb2.NODE_STATE_ERROR else "unsupported command",
                )
            )
        )
        await self._send_status(applied_state)

    async def _handle_configure(
        self,
        configure: control_pb2.Configure,
        stub: service_pb2_grpc.CoordinatorServiceStub,
        connection_index: int,
    ) -> None:
        """Apply a complete configuration truthfully and acknowledge it."""
        requested: dict[str, bool] = {
            self._short_stream_name(stream.stream_id): stream.enabled
            for stream in configure.request.streams
        }
        previous_enabled: set[str] = set(self.enabled_streams)
        self.enabled_streams = {
            stream for stream in self.streams if requested.get(stream, stream in self.enabled_streams)
        }
        if self._streaming and self.enabled_streams != previous_enabled:
            await self._stop_sender()
            self.stream_epoch += 1
            self._start_senders(stub, connection_index)
            self._streaming = True
        applied: capability_pb2.AppliedConfiguration = self._applied_configuration()
        await self._send_node_message(
            control_pb2.NodeMessage(
                configure_ack=control_pb2.ConfigureAck(
                    command_id=configure.command_id,
                    applied=applied,
                )
            )
        )
        await self._send_status(
            control_pb2.NODE_STATE_STREAMING if self._streaming else control_pb2.NODE_STATE_READY
        )

    async def _send_calibration(self) -> None:
        """Send exact wide-camera calibration for a synthetic dual rig."""
        if self.camera != CameraMode.DUAL:
            return
        await self._send_node_message(
            control_pb2.NodeMessage(
                calibration=calibration_pb2.CalibrationReport(
                    node_id=self.node_id,
                    session_id=self.session_id,
                    stream_epoch=self.stream_epoch,
                    cameras=[
                        calibration_pb2.CameraCalibration(
                            stream_id=VIDEO_WIDE,
                            intrinsics=self._camera_intrinsics_proto(),
                            parent_stream_id="",
                            calibration_id=1,
                        )
                    ],
                )
            )
        )

    def _applied_configuration(self) -> capability_pb2.AppliedConfiguration:
        """Build the complete truthful synthetic applied configuration."""
        return capability_pb2.AppliedConfiguration(
            streams=[
                capability_pb2.AppliedStreamConfig(
                    stream_id=self._protocol_stream_id(stream),
                    enabled=stream in self.enabled_streams,
                    supported=stream in self.streams,
                    detail=(
                        "synthetic"
                        if stream in self.streams
                        else "disabled by --streams"
                    ),
                )
                for stream in ALL_STREAMS
            ]
        )

    async def _send_status(self, state: int) -> None:
        """Send a current node health snapshot."""
        await self._send_node_message(
            control_pb2.NodeMessage(
                status=control_pb2.NodeStatus(
                    state=state,
                    stream_epoch=self.stream_epoch,
                    last_sequence=self.sent_count,
                    local_drops=0,
                    last_capture_to_send_ns=0,
                    last_error="",
                    streams=[
                        capability_pb2.StreamTelemetry(
                            stream_id=self._protocol_stream_id(stream),
                            stream_epoch=self.stream_epoch,
                            last_sequence=self.sent_count,
                            local_drops=0,
                            queue_depth=0,
                            rate_hz=float(self.imu_rate if stream == "imu" else self.fps),
                        )
                        for stream in sorted(self.enabled_streams)
                    ],
                    thermal_state=capability_pb2.THERMAL_STATE_NOMINAL,
                    battery_level=1.0,
                    applied_configuration=self._applied_configuration(),
                    recording=control_pb2.RecordingState(
                        recording_id=self.recording_id,
                        active=self._streaming,
                    ),
                )
            )
        )

    async def _send_node_message(self, message: control_pb2.NodeMessage) -> None:
        """Queue one message on the active reliable Control stream."""
        request_queue: asyncio.Queue[control_pb2.NodeMessage | None] | None = self._request_queue
        if request_queue is not None:
            await request_queue.put(message)

    async def _stop_sender(self) -> None:
        """Cancel the sole active sample sender, if any."""
        sender_task: asyncio.Task[None] | None = self._sender_task
        self._sender_task = None
        tasks: list[asyncio.Task[None]] = list(self._sender_tasks.values())
        self._sender_tasks.clear()
        if sender_task is not None and sender_task not in tasks:
            tasks.append(sender_task)
        task: asyncio.Task[None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._streaming = False

    def _start_senders(
        self,
        stub: service_pb2_grpc.CoordinatorServiceStub,
        connection_index: int,
    ) -> None:
        """Start one independent task for every enabled synthetic stream."""
        senders = {
            "video": lambda: self._stream_video(stub, connection_index),
            "pose": lambda: self._stream_poses(stub),
            "imu": lambda: self._stream_imu(stub),
            "depth": lambda: self._stream_depth(stub),
            "confidence": lambda: self._stream_confidence(stub),
        }
        stream: str
        for stream in sorted(self.enabled_streams):
            self._sender_tasks[stream] = asyncio.create_task(senders[stream]())
        self._sender_task = self._sender_tasks.get("video")

    @staticmethod
    def _protocol_stream_id(stream: str) -> str:
        """Map a CLI stream name to its fixed protocol identifier."""
        return {
            "video": VIDEO_WIDE,
            "pose": POSE_ARKIT,
            "imu": IMU_MOTION,
            "depth": DEPTH_ARKIT,
            "confidence": CONFIDENCE_ARKIT,
        }[stream]

    @staticmethod
    def _short_stream_name(stream_id: str) -> str:
        """Map a fixed protocol identifier to its CLI stream name."""
        return {
            VIDEO_WIDE: "video",
            POSE_ARKIT: "pose",
            IMU_MOTION: "imu",
            DEPTH_ARKIT: "depth",
            CONFIDENCE_ARKIT: "confidence",
        }.get(stream_id, stream_id)

    async def _stream_video(
        self,
        stub: service_pb2_grpc.CoordinatorServiceStub,
        connection_index: int,
    ) -> None:
        """Pace one epoch through the typed client-streaming RPC."""
        self._active_senders += 1
        self.max_active_senders = max(self.max_active_senders, self._active_senders)
        epoch: int = self.stream_epoch
        if self.video_start_delay_seconds > 0.0:
            await asyncio.sleep(self.video_start_delay_seconds)

        async def paced_samples() -> AsyncIterator[video_pb2.VideoSample]:
            async for sequence, sample in self._paced_sequence():
                source_timestamp_ns: int = self._source_timestamp_ns(sequence, self.fps)
                send_timestamp_ns: int = time.monotonic_ns()
                self.sent_count = sequence
                yield video_pb2.VideoSample(
                    identity=common_pb2.SampleIdentity(
                        node_id=self.node_id,
                        stream_id=VIDEO_WIDE,
                        session_id=self.session_id,
                        stream_epoch=epoch,
                        sequence=sequence,
                        capture_id=sequence,
                        source_timestamp_ns=source_timestamp_ns,
                        clock_domain_id="python_monotonic",
                    ),
                    keyframe=sample.keyframe,
                    codec_config_id=1,
                    send_timestamp_ns=send_timestamp_ns,
                    payload=sample.data,
                )

        try:
            await stub.StreamVideo(paced_samples())
            if connection_index < self.reconnect and not self._closing.is_set():
                channel: grpc.aio.Channel | None = self._channel
                if channel is not None:
                    await channel.close()
        finally:
            self._active_senders -= 1

    async def _stream_poses(self, stub: service_pb2_grpc.CoordinatorServiceStub) -> None:
        """Stream deterministic camera poses independently from video transport."""
        epoch: int = self.stream_epoch

        async def samples() -> AsyncIterator[pose_pb2.PoseSample]:
            sequence: int = 0
            started_at: float = time.monotonic()
            for _loop_index in range(self.loop_count):
                for _sample in self.samples:
                    sequence += 1
                    await self._pace(started_at, sequence, self.fps)
                    identity: common_pb2.SampleIdentity = self._identity(
                        POSE_ARKIT,
                        epoch,
                        sequence,
                    )
                    translation: tuple[float, float, float] = (
                        self.pose_translation
                        if self.pose_translation is not None
                        else (sequence * 0.01, 0.0, 0.0)
                    )
                    quaternion_xyzw: tuple[float, float, float, float] = (
                        self.pose_quaternion_xyzw
                        if self.pose_quaternion_xyzw is not None
                        else (0.0, 0.0, 0.0, 1.0)
                    )
                    yield pose_pb2.PoseSample(
                        identity=identity,
                        world=pose_pb2.WorldPose(
                            translation_x=translation[0],
                            translation_y=translation[1],
                            translation_z=translation[2],
                            quaternion_x=quaternion_xyzw[0],
                            quaternion_y=quaternion_xyzw[1],
                            quaternion_z=quaternion_xyzw[2],
                            quaternion_w=quaternion_xyzw[3],
                            intrinsics=self._camera_intrinsics_proto(),
                        ),
                    )

        await stub.StreamPoses(samples())

    async def _stream_imu(self, stub: service_pb2_grpc.CoordinatorServiceStub) -> None:
        """Stream IMU from a task independent of every image sender."""
        epoch: int = self.stream_epoch
        sample_count: int = max(1, round(len(self.samples) * self.loop_count * self.imu_rate / self.fps))

        async def samples() -> AsyncIterator[imu_pb2.ImuSample]:
            started_at: float = time.monotonic()
            sequence: int
            for sequence in range(1, sample_count + 1):
                await self._pace(started_at, sequence, self.imu_rate)
                phase: float = sequence / self.imu_rate
                yield imu_pb2.ImuSample(
                    identity=self._identity(
                        IMU_MOTION,
                        epoch,
                        sequence,
                        rate_hz=self.imu_rate,
                    ),
                    accel_x=phase,
                    accel_y=phase * 2.0,
                    accel_z=1.0,
                    gyro_x=phase * 0.1,
                    gyro_y=phase * 0.2,
                    gyro_z=phase * 0.3,
                )

        await stub.StreamImu(samples())

    async def _stream_depth(self, stub: service_pb2_grpc.CoordinatorServiceStub) -> None:
        """Stream deterministic uint16 millimeter depth images."""
        epoch: int = self.stream_epoch

        async def samples() -> AsyncIterator[depth_pb2.DepthSample]:
            async for sequence, _sample in self._paced_sequence():
                depth_hw: np.ndarray = generate_synthetic_depth(16, 12, sequence)
                yield depth_pb2.DepthSample(
                    identity=self._identity(DEPTH_ARKIT, epoch, sequence),
                    width=16,
                    height=12,
                    row_stride_bytes=32,
                    encoding=depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE,
                    unit_scale=0.001,
                    invalid_value=0,
                    data=encode_depth_meters(depth_hw),
                )

        await stub.StreamDepth(samples())

    async def _stream_confidence(
        self,
        stub: service_pb2_grpc.CoordinatorServiceStub,
    ) -> None:
        """Stream deterministic categorical confidence matching depth captures."""
        epoch: int = self.stream_epoch

        async def samples() -> AsyncIterator[depth_pb2.ConfidenceSample]:
            async for sequence, _sample in self._paced_sequence():
                pattern: bytes = bytes((index + sequence) % 3 for index in range(16 * 12))
                yield depth_pb2.ConfidenceSample(
                    identity=self._identity(CONFIDENCE_ARKIT, epoch, sequence),
                    width=16,
                    height=12,
                    row_stride_bytes=16,
                    data=pattern,
                )

        await stub.StreamConfidence(samples())

    def _identity(
        self,
        stream_id: str,
        epoch: int,
        sequence: int,
        *,
        rate_hz: int | None = None,
    ) -> common_pb2.SampleIdentity:
        """Build one complete synthetic V6 identity."""
        timestamp_rate_hz: int = self.fps if rate_hz is None else rate_hz
        return common_pb2.SampleIdentity(
            node_id=self.node_id,
            stream_id=stream_id,
            session_id=self.session_id,
            stream_epoch=epoch,
            sequence=sequence,
            capture_id=sequence,
            source_timestamp_ns=self._source_timestamp_ns(sequence, timestamp_rate_hz),
            clock_domain_id="python_monotonic",
        )

    def _camera_intrinsics_proto(self) -> pose_pb2.CameraIntrinsics:
        """Return configured or legacy-default synthetic intrinsics."""
        intrinsics: Intrinsics | None = self.intrinsics
        if intrinsics is None:
            return pose_pb2.CameraIntrinsics(
                fx=150.0,
                fy=150.0,
                cx=80.0,
                cy=48.0,
                width=160,
                height=96,
            )
        if (
            intrinsics.fl_x is None
            or intrinsics.fl_y is None
            or intrinsics.cx is None
            or intrinsics.cy is None
        ):
            raise ValueError("synthetic intrinsics must define focal lengths and principal point")
        return pose_pb2.CameraIntrinsics(
            fx=float(intrinsics.fl_x),
            fy=float(intrinsics.fl_y),
            cx=float(intrinsics.cx),
            cy=float(intrinsics.cy),
            width=intrinsics.width,
            height=intrinsics.height,
        )

    def _source_timestamp_ns(self, sequence: int, rate_hz: int) -> int:
        """Return one deterministic epoch timestamp shared by video and pose."""
        return self._source_timestamp_base_ns + round((sequence - 1) * 1_000_000_000 / rate_hz)

    async def _paced_sequence(self) -> AsyncIterator[tuple[int, SyntheticSample]]:
        """Yield each repeated synthetic sample on the shared image cadence."""
        sequence: int = 0
        started_at: float = time.monotonic()
        for _loop_index in range(self.loop_count):
            sample: SyntheticSample
            for sample in self.samples:
                sequence += 1
                await self._pace(started_at, sequence, self.fps)
                yield sequence, sample

    @staticmethod
    async def _pace(started_at: float, sequence: int, rate_hz: int) -> None:
        """Pace one sequence number against a monotonic start time."""
        target: float = started_at + (sequence - 1) / rate_hz
        delay: float = target - time.monotonic()
        if delay > 0.0:
            await asyncio.sleep(delay)


async def _run_cli_node(
    host: str,
    port: int,
    loop_count: int,
    fps: int,
    reconnect: int,
    streams: str,
    imu_rate: int,
) -> None:
    """Run one CLI node until interrupted."""
    node: SyntheticNode = SyntheticNode(
        host=host,
        port=port,
        loop_count=loop_count,
        fps=fps,
        reconnect=reconnect,
        streams=streams,
        imu_rate=imu_rate,
    )
    print(f"Connecting synthetic node to {host}:{port}", flush=True)
    try:
        await node.run()
    finally:
        await node.close()


def main(
    host: str = "127.0.0.1",
    port: int = DEFAULT_COORDINATOR_PORT,
    loop_count: int = 1,
    fps: int = 30,
    reconnect: int = 0,
    streams: str = "video,pose,imu,depth,confidence",
    imu_rate: int = 100,
) -> None:
    """Run the synthetic gRPC node from the command line."""
    asyncio.run(_run_cli_node(host, port, loop_count, fps, reconnect, streams, imu_rate))


if __name__ == "__main__":
    tyro.cli(main)
