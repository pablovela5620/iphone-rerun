"""Control fencing and ordered sample admission."""

import time
from dataclasses import dataclass, field
from typing import Final, Literal, TypeAlias

from iphone_rerun.observations import ObservedIdentity
from iphone_rerun.streams import (
    CONFIDENCE_ARKIT,
    DEPTH_ARKIT,
    DEPTH_LIDAR,
    IMU_MOTION,
    POSE_ARKIT,
    POSE_MOTION,
    VIDEO_ULTRAWIDE,
    VIDEO_WIDE,
    CameraMode,
)
from iphone_rerun.v1 import common_pb2

StreamName: TypeAlias = Literal["video", "pose", "imu", "depth", "confidence"]
RejectionKind: TypeAlias = Literal[
    "superseded",
    "unsupported",
    "stale_session",
    "epoch_regressed",
    "stale_timestamp",
    "sequence",
    "capture_id",
]


@dataclass(frozen=True, slots=True)
class CameraAdmission:
    """Data and calibration stream contract for one known camera mode."""

    streams_by_rpc: dict[StreamName, frozenset[str]]
    """Exact stream identifiers admitted by each data RPC."""
    extra_calibration_streams: frozenset[str]
    """Non-video streams allowed to carry camera calibration."""


_CAMERA_ADMISSION: Final[dict[CameraMode, CameraAdmission]] = {
    CameraMode.ARKIT: CameraAdmission(
        streams_by_rpc={
            "video": frozenset({VIDEO_WIDE}),
            "pose": frozenset({POSE_ARKIT}),
            "imu": frozenset({IMU_MOTION}),
            "depth": frozenset({DEPTH_ARKIT}),
            "confidence": frozenset({CONFIDENCE_ARKIT}),
        },
        extra_calibration_streams=frozenset(),
    ),
    CameraMode.DUAL: CameraAdmission(
        streams_by_rpc={
            "video": frozenset({VIDEO_WIDE, VIDEO_ULTRAWIDE}),
            "pose": frozenset({POSE_MOTION}),
            "imu": frozenset({IMU_MOTION}),
            "depth": frozenset({DEPTH_LIDAR}),
            "confidence": frozenset(),
        },
        extra_calibration_streams=frozenset({DEPTH_LIDAR}),
    ),
}

_ALLOWED_STREAMS_BY_CAMERA: Final[dict[StreamName, dict[CameraMode, frozenset[str]]]] = {
    stream_name: {
        camera: admission.streams_by_rpc[stream_name]
        for camera, admission in _CAMERA_ADMISSION.items()
    }
    for stream_name in ("video", "pose", "imu", "depth", "confidence")
}


def camera_mode_from_wire(camera: str) -> CameraMode | str:
    """Convert known wire camera names once while preserving legacy strings."""
    try:
        return CameraMode(camera)
    except ValueError:
        return camera


def allowed_calibration_streams(
    camera: CameraMode | str,
    supported_streams: frozenset[str],
) -> frozenset[str]:
    """Return supported calibration streams without tightening legacy video."""
    video_streams: frozenset[str] = frozenset(
        stream_id for stream_id in supported_streams if stream_id.startswith("video/")
    )
    if not isinstance(camera, CameraMode):
        return video_streams
    return video_streams | (
        _CAMERA_ADMISSION.get(camera, CameraAdmission({}, frozenset())).extra_calibration_streams
        & supported_streams
    )


@dataclass(frozen=True, slots=True)
class ControlFence:
    """Immutable Control ownership captured when a data RPC starts."""

    connection_token: str
    """Opaque token identifying the owning Control RPC."""
    generation: int
    """Monotonic generation of the owning Control RPC."""
    camera: CameraMode | str
    """Known camera mode or preserved legacy camera string."""


@dataclass(frozen=True, slots=True)
class Admission:
    """Typed metadata produced for one accepted sample identity."""

    gap: int
    """Number of missing sequences immediately before this sample."""
    receive_monotonic: float
    """Coordinator monotonic receive time."""
    camera: CameraMode | str
    """Camera mode captured by the owning Control fence."""
    control_generation: int
    """Generation of the owning Control RPC."""


@dataclass(frozen=True, slots=True)
class Rejection:
    """Behavior required for one rejected sample identity."""

    kind: RejectionKind
    """Stable category used for drop accounting and stale-session logging."""
    reason: str = ""
    """Exact gRPC abort detail for fatal protocol rejections."""

    @property
    def fatal(self) -> bool:
        """Return whether this rejection must abort the data RPC."""
        return bool(self.reason)


@dataclass(slots=True)
class AdmissionLedger:
    """Own cross-RPC ordering, deduplication, and observation state."""

    _highest_epochs: dict[tuple[str, str], int] = field(default_factory=dict)
    """Highest accepted epoch keyed by node and stream."""
    _last_sequences: dict[tuple[str, str, int], int] = field(default_factory=dict)
    """Last accepted sequence keyed by node, stream, and epoch."""
    _last_capture_ids: dict[tuple[str, str, int], int] = field(default_factory=dict)
    """Last accepted capture id keyed by node, stream, and epoch."""
    _highest_source_timestamps: dict[tuple[str, str, str], int] = field(
        default_factory=dict
    )
    """Highest source timestamp keyed by node, stream, and clock domain."""
    _observed_identities_by_recording: dict[str, set[ObservedIdentity]] = field(
        default_factory=dict
    )
    """Accepted identities grouped for recording sidecars."""

    def reset_node_timestamps(self, node_id: str) -> None:
        """Forget source timestamp high-water marks after a node hello."""
        self._highest_source_timestamps = {
            key: timestamp
            for key, timestamp in self._highest_source_timestamps.items()
            if key[0] != node_id
        }

    def admit(
        self,
        identity: common_pb2.SampleIdentity,
        fence: ControlFence,
        *,
        stream_name: StreamName,
        peer: str,
        active_peer: str | None,
        connection_token: str | None,
        control_generation: int,
        active_node_id: str,
        session_id: str,
        recording_id: str,
        capability_supported: bool,
    ) -> Admission | Rejection:
        """Apply generation, mode, capability, identity, and ordering rules."""
        if (
            peer != active_peer
            or connection_token != fence.connection_token
            or control_generation != fence.generation
        ):
            return Rejection(
                kind="superseded",
                reason=f"{stream_name} RPC belongs to a superseded Control generation",
            )
        known_camera: bool = isinstance(fence.camera, CameraMode) and fence.camera in _CAMERA_ADMISSION
        if known_camera:
            stream_matches: bool = identity.stream_id in _ALLOWED_STREAMS_BY_CAMERA[
                stream_name
            ][fence.camera]
        else:
            stream_matches = (
                (stream_name == "video" and identity.stream_id.startswith("video/"))
                or (stream_name == "imu" and identity.stream_id == IMU_MOTION)
            )
        if (
            identity.node_id != active_node_id
            or not stream_matches
            or not capability_supported
        ):
            return Rejection(kind="unsupported")
        if identity.session_id != session_id:
            return Rejection(kind="stale_session")
        stream_key: tuple[str, str] = (identity.node_id, identity.stream_id)
        timestamp_key: tuple[str, str, str] = (*stream_key, identity.clock_domain_id)
        previous_epoch: int | None = self._highest_epochs.get(stream_key)
        if previous_epoch is not None and identity.stream_epoch < previous_epoch:
            return Rejection(kind="epoch_regressed", reason="stream epoch regressed")
        previous_source_timestamp: int | None = self._highest_source_timestamps.get(
            timestamp_key
        )
        if (
            previous_source_timestamp is not None
            and identity.source_timestamp_ns < previous_source_timestamp
        ):
            return Rejection(kind="stale_timestamp")
        if previous_epoch is None or identity.stream_epoch > previous_epoch:
            self._highest_epochs[stream_key] = identity.stream_epoch
            self._last_sequences = {
                key: sequence
                for key, sequence in self._last_sequences.items()
                if key[:2] != stream_key
            }
            self._last_capture_ids = {
                key: capture_id
                for key, capture_id in self._last_capture_ids.items()
                if key[:2] != stream_key
            }
        sequence_key: tuple[str, str, int] = (*stream_key, identity.stream_epoch)
        previous_sequence: int = self._last_sequences.get(sequence_key, 0)
        if identity.sequence <= previous_sequence:
            return Rejection(kind="sequence")
        gap: int = max(0, identity.sequence - previous_sequence - 1)
        self._last_sequences[sequence_key] = identity.sequence
        previous_capture_id: int = self._last_capture_ids.get(sequence_key, 0)
        if identity.capture_id == 0 or identity.capture_id <= previous_capture_id:
            return Rejection(kind="capture_id")
        self._last_capture_ids[sequence_key] = identity.capture_id
        self._highest_source_timestamps[timestamp_key] = identity.source_timestamp_ns
        if recording_id:
            self._observed_identities_by_recording.setdefault(recording_id, set()).add(
                ObservedIdentity(
                    node_id=identity.node_id,
                    stream_id=identity.stream_id,
                    epoch=identity.stream_epoch,
                    sequence=identity.sequence,
                    capture_id=identity.capture_id,
                    source_timestamp_ns=identity.source_timestamp_ns,
                )
            )
        return Admission(
            gap=gap,
            receive_monotonic=time.monotonic(),
            camera=fence.camera,
            control_generation=fence.generation,
        )

    def observations(self, recording_id: str) -> set[ObservedIdentity]:
        """Return a detached set of accepted identities for one recording."""
        return set(self._observed_identities_by_recording.get(recording_id, set()))

    def replace_observations(
        self,
        recording_id: str,
        identities: set[ObservedIdentity],
    ) -> None:
        """Replace accepted identities for one recording."""
        self._observed_identities_by_recording[recording_id] = set(identities)

    def discard_observations(self, recording_id: str) -> None:
        """Forget observations after their durable sidecar is written."""
        self._observed_identities_by_recording.pop(recording_id, None)
