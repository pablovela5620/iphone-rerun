"""Sensor-stream dispatch, admission fencing, and observation persistence."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

import grpc

from iphone_rerun.admission import (
    Admission,
    AdmissionLedger,
    ControlFence,
    Rejection,
    StreamName,
)
from iphone_rerun.health_store import HealthStore
from iphone_rerun.node_registry import NodeConnection, NodeRegistry
from iphone_rerun.observations import (
    LiveObservationSidecar,
    ObservedIdentity,
    read_live_observations,
    write_live_observations,
)
from iphone_rerun.samples import (
    ConfidenceSampleEvent,
    DepthSampleEvent,
    ImuSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
    pose_event_from_proto,
)
from iphone_rerun.sample_validation import (
    validate_depth_sample,
    validate_image_layout,
    validate_pose_sample,
)
from iphone_rerun.v1 import (
    common_pb2,
    depth_pb2,
    imu_pb2,
    pose_pb2,
    video_pb2,
)


class IdentitySample(Protocol):
    """Structural boundary shared by all streamed sample protobufs."""

    identity: common_pb2.SampleIdentity
    """Protocol identity carried by the sample."""


SampleT = TypeVar("SampleT", bound=IdentitySample)
EventT = TypeVar("EventT")
SummaryT = TypeVar("SummaryT")


@dataclass(slots=True)
class OnceLogger:
    """Print each named warning at most once per coordinator process."""

    _keys: set[str] = field(default_factory=set)

    def print_once(self, key: str, message: str) -> None:
        """Print ``message`` only on the first use of ``key``."""
        if key in self._keys:
            return
        self._keys.add(key)
        print(message, flush=True)


class DataStreams:
    """Own data-RPC dispatch, shared admission, and observation sidecars."""

    def __init__(
        self,
        *,
        session_id: str,
        registry: NodeRegistry,
        health: HealthStore,
        observation_root: Path,
        on_sample: Callable[[VideoSampleEvent], None],
        on_pose: Callable[[PoseSampleEvent], None],
        on_imu: Callable[[ImuSampleEvent], None],
        on_depth: Callable[[DepthSampleEvent], None],
        on_confidence: Callable[[ConfidenceSampleEvent], None],
    ) -> None:
        """Create stream dispatchers around one admission ledger."""
        self.session_id: str = session_id
        self.registry: NodeRegistry = registry
        self.health: HealthStore = health
        self.observation_root: Path = observation_root
        self.on_sample: Callable[[VideoSampleEvent], None] = on_sample
        self.on_pose: Callable[[PoseSampleEvent], None] = on_pose
        self.on_imu: Callable[[ImuSampleEvent], None] = on_imu
        self.on_depth: Callable[[DepthSampleEvent], None] = on_depth
        self.on_confidence: Callable[[ConfidenceSampleEvent], None] = on_confidence
        self.admission: AdmissionLedger = AdmissionLedger()
        self._once_logger: OnceLogger = OnceLogger()

    async def stream_video(
        self,
        request_iterator: AsyncIterator[video_pb2.VideoSample],
        context: Any,
    ) -> video_pb2.VideoStreamSummary:
        """Accept one ordered client-streaming video RPC."""
        return await self._consume_stream(
            request_iterator,
            context,
            stream_name="video",
            from_proto=VideoSampleEvent.from_proto,
            on_event=self.on_sample,
            summary_factory=lambda count: video_pb2.VideoStreamSummary(received_count=count),
            keyframe=lambda sample: sample.keyframe,
            capture_to_send_ns=lambda sample: sample.send_timestamp_ns
            - sample.identity.source_timestamp_ns,
        )

    async def stream_poses(
        self,
        request_iterator: AsyncIterator[pose_pb2.PoseSample],
        context: Any,
    ) -> pose_pb2.PoseStreamSummary:
        """Accept one ordered client-streaming full-pose or attitude RPC."""
        return await self._consume_stream(
            request_iterator,
            context,
            stream_name="pose",
            from_proto=pose_event_from_proto,
            on_event=self.on_pose,
            summary_factory=lambda count: pose_pb2.PoseStreamSummary(received_count=count),
            validate=validate_pose_sample,
        )

    async def stream_imu(
        self,
        request_iterator: AsyncIterator[imu_pb2.ImuSample],
        context: Any,
    ) -> imu_pb2.ImuStreamSummary:
        """Accept one ordered client-streaming raw IMU RPC."""
        return await self._consume_stream(
            request_iterator,
            context,
            stream_name="imu",
            from_proto=ImuSampleEvent.from_proto,
            on_event=self.on_imu,
            summary_factory=lambda count: imu_pb2.ImuStreamSummary(received_count=count),
        )

    async def stream_depth(
        self,
        request_iterator: AsyncIterator[depth_pb2.DepthSample],
        context: Any,
    ) -> depth_pb2.DepthStreamSummary:
        """Accept one ordered client-streaming uint16 millimeter depth RPC."""
        return await self._consume_stream(
            request_iterator,
            context,
            stream_name="depth",
            from_proto=DepthSampleEvent.from_proto,
            on_event=self.on_depth,
            summary_factory=lambda count: depth_pb2.DepthStreamSummary(received_count=count),
            validate=validate_depth_sample,
            should_emit=lambda identity: self.health.supports_stream(
                identity.node_id,
                identity.stream_id,
            ),
        )

    async def stream_confidence(
        self,
        request_iterator: AsyncIterator[depth_pb2.ConfidenceSample],
        context: Any,
    ) -> depth_pb2.ConfidenceStreamSummary:
        """Accept one ordered client-streaming ARKit confidence RPC."""
        return await self._consume_stream(
            request_iterator,
            context,
            stream_name="confidence",
            from_proto=ConfidenceSampleEvent.from_proto,
            on_event=self.on_confidence,
            summary_factory=lambda count: depth_pb2.ConfidenceStreamSummary(received_count=count),
            validate=lambda sample: (
                None
                if validate_image_layout(
                    sample.width,
                    sample.height,
                    sample.row_stride_bytes,
                    1,
                    sample.data,
                )
                else "invalid confidence image layout"
            ),
            should_emit=lambda identity: self.health.supports_stream(
                identity.node_id,
                identity.stream_id,
            ),
        )

    async def _consume_stream(
        self,
        request_iterator: AsyncIterator[SampleT],
        context: Any,
        *,
        stream_name: StreamName,
        from_proto: Callable[..., EventT],
        on_event: Callable[[EventT], None],
        summary_factory: Callable[[int], SummaryT],
        validate: Callable[[SampleT], str | None] | None = None,
        should_emit: Callable[[common_pb2.SampleIdentity], bool] | None = None,
        keyframe: Callable[[SampleT], bool] | None = None,
        capture_to_send_ns: Callable[[SampleT], int] | None = None,
    ) -> SummaryT:
        """Consume one fenced, ordered sensor stream through shared admission."""
        received_count: int = 0
        peer_connections: dict[str, NodeConnection] = self.registry.by_peer(context.peer())
        try:
            first_sample: SampleT = await anext(request_iterator)
        except StopAsyncIteration:
            return summary_factory(received_count)
        fence: ControlFence = await self._require_active_peer(
            context,
            stream_name,
            first_sample.identity.node_id,
            peer_connections.get(first_sample.identity.node_id),
        )

        async def samples() -> AsyncIterator[SampleT]:
            """Restore the first sample consumed to resolve node ownership."""
            yield first_sample
            async for remaining_sample in request_iterator:
                yield remaining_sample

        async for sample in samples():
            if validate is not None:
                rejection_reason: str | None = validate(sample)
                if rejection_reason is not None:
                    await context.abort(grpc.StatusCode.INVALID_ARGUMENT, rejection_reason)
            identity: common_pb2.SampleIdentity = sample.identity
            admission: Admission | None = await self._accept_identity(
                identity,
                context,
                stream_name,
                fence,
            )
            if admission is None:
                continue
            event: EventT = from_proto(
                sample,
                receive_monotonic=admission.receive_monotonic,
                admission_camera=admission.camera,
                control_generation=admission.control_generation,
            )
            if should_emit is None or should_emit(identity):
                on_event(event)
            received_count += 1
            self.health.record_accepted_sample(
                identity=identity,
                receive_monotonic=admission.receive_monotonic,
                gap=admission.gap,
                keyframe=False if keyframe is None else keyframe(sample),
                capture_to_send_ns=(
                    None if capture_to_send_ns is None else capture_to_send_ns(sample)
                ),
            )
        return summary_factory(received_count)

    async def _require_active_peer(
        self,
        context: Any,
        stream_name: str,
        node_id: str,
        connection: NodeConnection | None,
    ) -> ControlFence:
        """Capture the Control owner of a data RPC sharing its transport peer."""
        if connection is None:
            return await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"{stream_name} RPC must share the active Control connection",
            )
        return ControlFence(
            connection_token=connection.token,
            generation=connection.generation,
            camera=self.health.camera_for(node_id),
            node_id=node_id,
        )

    async def _accept_identity(
        self,
        identity: common_pb2.SampleIdentity,
        context: Any,
        stream_name: StreamName,
        fence: ControlFence,
    ) -> Admission | None:
        """Apply generation, mode, capability, identity, and ordering rules."""
        connection: NodeConnection | None = self.registry.get(fence.node_id)
        if connection is None or (
            context.peer() != connection.peer
            or connection.token != fence.connection_token
            or connection.generation != fence.generation
        ):
            result: Admission | Rejection = Rejection(
                kind="superseded",
                reason=f"{stream_name} RPC belongs to a superseded Control generation",
            )
        else:
            health_context: tuple[str, str, bool] | None = self.health.admission_context(
                fence.node_id,
                identity.stream_id,
            )
            if health_context is None:
                await context.abort(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    f"{stream_name} RPC has no active node health",
                )
                return None
            active_node_id: str = health_context[0]
            recording_id: str = health_context[1]
            capability_supported: bool = health_context[2]
            result = self.admission.admit(
                identity,
                fence,
                stream_name=stream_name,
                active_node_id=active_node_id,
                session_id=self.session_id,
                recording_id=recording_id,
                capability_supported=capability_supported,
            )
        if isinstance(result, Admission):
            return result
        if result.fatal:
            status_code: grpc.StatusCode = (
                grpc.StatusCode.FAILED_PRECONDITION
                if result.kind == "superseded"
                else grpc.StatusCode.INVALID_ARGUMENT
            )
            await context.abort(status_code, result.reason)
        self.health.record_rejection(
            fence.node_id,
            identity,
            unsupported=result.kind == "unsupported",
        )
        if result.kind == "stale_session":
            self._once_logger.print_once(
                "stale_session",
                f"warning: dropping stale-session samples ({identity.session_id!r}; current {self.session_id!r})",
            )
        return None

    def reset_node(self, node_id: str) -> None:
        """Reset one node's timestamp admission on a fresh Control generation."""
        self.admission.reset_node_timestamps(node_id)

    def observations(self, recording_id: str) -> set[ObservedIdentity]:
        """Return accepted live identities for one recording."""
        return self.admission.observations(recording_id)

    def replace_observations(
        self,
        recording_id: str,
        identities: set[ObservedIdentity],
    ) -> None:
        """Seed accepted identities through the public admission seam."""
        self.admission.replace_observations(recording_id, identities)

    def persist_live_observations(self, recording_id: str = "") -> None:
        """Persist this coordinator session's accepted live identities."""
        if not recording_id:
            return
        sidecar_path: Path = self.observation_root / f"{self.session_id}-{recording_id}.json"
        identities: set[ObservedIdentity] = self.admission.observations(recording_id)
        existing: LiveObservationSidecar | None = read_live_observations(sidecar_path)
        if existing is not None and existing.recording_id == recording_id:
            identities.update(existing.identities)
        sidecar: LiveObservationSidecar = LiveObservationSidecar(
            session_id=self.session_id,
            recording_id=recording_id,
            identities=sorted(identities),
        )
        write_live_observations(sidecar_path, sidecar)
        self.admission.discard_observations(recording_id)
