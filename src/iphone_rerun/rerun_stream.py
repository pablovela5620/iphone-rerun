"""Thread-safe bridge from ingest samples to a Rerun binary stream."""

from _thread import LockType
from collections import deque
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Final, Protocol, Self, TypeAlias, runtime_checkable
from uuid import uuid4

import rerun as rr
from rerun.recording_stream import BinaryStream

from iphone_rerun.samples import AssociatedFrame, PoseSampleEvent, VideoSampleEvent

TRAJECTORY_CAPACITY: Final[int] = 2000
# Rebuilding a growing LineStrips3D is O(n) per pose; at 30 Hz, log it at 5 Hz.
TRAJECTORY_LOG_STRIDE: Final[int] = 6

WorldKey: TypeAlias = tuple[str, int]
CalibrationKey: TypeAlias = tuple[tuple[int, int, int, int], tuple[int, int]]


@runtime_checkable
class RecordingSink(Protocol):
    """Rerun recording operations used by the coordinator mapping."""

    def set_time(self, timeline: str, *, duration: float) -> None:
        """Set the current duration timeline value."""

    def log(self, entity_path: str, archetype: Any, *, static: bool = False) -> None:
        """Log one archetype at an entity path."""


@runtime_checkable
class BinarySink(Protocol):
    """Readable serialized Rerun stream boundary."""

    def read(self) -> bytes | None:
        """Read currently buffered bytes when available."""


@dataclass(slots=True)
class VideoLogger:
    """Log H.264 samples and expose their serialized RRD bytes."""

    recording: RecordingSink
    """Recording receiving video and status archetypes."""
    stream: BinarySink
    """In-memory binary sink used by the embedded viewer."""
    _lock: LockType
    """Lock serializing the ingest producer and viewer consumer."""
    _base_timestamp_ns_by_node: dict[str, int] = field(default_factory=dict)
    """First source timestamp for each node, retained across epoch changes."""
    _latest_time_seconds: float = 0.0
    """Latest normalized video timeline position in seconds."""
    trajectory_capacity: int = TRAJECTORY_CAPACITY
    """Maximum camera positions retained in the visible trajectory."""
    _world_logged: bool = False
    """Whether the static right-handed Y-up world coordinates were logged."""
    _last_calibration_by_world: dict[WorldKey, CalibrationKey] = field(
        default_factory=dict
    )
    """Last rounded pinhole calibration for every node-local ARKit world."""
    _latest_pinhole: tuple[float, float, float, float, int, int] | None = None
    """Latest exact pinhole values retained for late-join replay."""
    _trajectory_world: WorldKey | None = None
    """Node and epoch whose positions form the active trajectory."""
    _trajectory: deque[tuple[float, float, float]] = field(init=False)
    """Bounded camera positions in the active node-local ARKit world."""
    _trajectory_pose_count: int = 0
    """Pose samples accumulated in the active trajectory world."""

    def __post_init__(self) -> None:
        """Initialize capacity-dependent trajectory storage."""
        if self.trajectory_capacity <= 0:
            raise ValueError("trajectory_capacity must be positive")
        self._trajectory = deque(maxlen=self.trajectory_capacity)

    @classmethod
    def create(cls, application_id: str) -> Self:
        """Create a recording backed by a readable binary stream.

        Args:
            application_id: Rerun application identifier.

        Returns:
            Ready-to-use video logger.
        """
        recording_id: str = uuid4().hex
        recording: rr.RecordingStream = rr.RecordingStream(
            application_id=application_id,
            recording_id=recording_id,
        )
        stream: BinaryStream = recording.binary_stream()
        return cls(
            recording=recording,
            stream=stream,
            _lock=Lock(),
        )

    def log_sample(self, sample: VideoSampleEvent) -> None:
        """Log one H.264 access unit at its normalized presentation time.

        Args:
            sample: Ingest sample containing Annex-B H.264 bytes.
        """
        self.log_frame(AssociatedFrame(video=sample, pose=None))

    def log_frame(self, frame: AssociatedFrame) -> None:
        """Log one associated, video-only, or pose-only capture.

        Args:
            frame: Independently transported capture sides joined by identity.
        """
        sample: VideoSampleEvent | PoseSampleEvent | None = frame.video or frame.pose
        if sample is None:
            raise ValueError("associated frame must contain video or pose")
        with self._lock:
            self._set_time(sample)
            if frame.pose is not None:
                self._log_pose(frame.pose)
                if frame.video is not None:
                    self._log_video(frame.video, "world/camera/pinhole/video")
                return
            if frame.video is not None:
                self._log_video(frame.video, f"video/{frame.video.node_id}")

    def _set_time(self, sample: VideoSampleEvent | PoseSampleEvent) -> None:
        """Set the normalized per-node source-timestamp timeline."""
        base_timestamp_ns: int = self._base_timestamp_ns_by_node.setdefault(
            sample.node_id,
            sample.source_timestamp_ns,
        )
        relative_pts_ns: int = sample.source_timestamp_ns - base_timestamp_ns
        relative_seconds: float = relative_pts_ns / 1_000_000_000.0
        self._latest_time_seconds = relative_seconds
        self.recording.set_time("video", duration=relative_seconds)

    def _log_video(self, sample: VideoSampleEvent, entity_path: str) -> None:
        """Log one H.264 access unit at the current time."""
        self.recording.log(
            entity_path,
            rr.VideoStream(
                codec=rr.VideoCodec.H264,
                sample=sample.payload,
                is_keyframe=sample.keyframe,
            ),
        )

    def _log_pose(self, sample: PoseSampleEvent) -> None:
        """Log one camera transform, calibration, and bounded trajectory."""
        if not self._world_logged:
            self.recording.log(
                "world",
                rr.ViewCoordinates.RIGHT_HAND_Y_UP,
                static=True,
            )
            self._world_logged = True
        self.recording.log(
            "world/camera",
            rr.Transform3D(
                translation=sample.translation,
                quaternion=rr.Quaternion(xyzw=list(sample.quaternion_xyzw)),
            ),
        )
        rounded_intrinsics: tuple[int, int, int, int] = tuple(
            round(value) for value in sample.intrinsics_fx_fy_cx_cy
        )
        calibration: CalibrationKey = (
            rounded_intrinsics,
            sample.resolution_wh,
        )
        world_key: WorldKey = (sample.node_id, sample.stream_epoch)
        if self._last_calibration_by_world.get(world_key) != calibration:
            fx: float = sample.intrinsics_fx_fy_cx_cy[0]
            fy: float = sample.intrinsics_fx_fy_cx_cy[1]
            cx: float = sample.intrinsics_fx_fy_cx_cy[2]
            cy: float = sample.intrinsics_fx_fy_cx_cy[3]
            width: int = sample.resolution_wh[0]
            height: int = sample.resolution_wh[1]
            self._log_pinhole(fx, fy, cx, cy, width, height)
            self._last_calibration_by_world[world_key] = calibration
            self._latest_pinhole = (fx, fy, cx, cy, width, height)
        if self._trajectory_world != world_key:
            self._trajectory_world = world_key
            self._trajectory.clear()
            self._trajectory_pose_count = 0
        self._trajectory.append(sample.translation)
        self._trajectory_pose_count += 1
        should_log_trajectory: bool = (
            self._trajectory_pose_count == 1
            or self._trajectory_pose_count % TRAJECTORY_LOG_STRIDE == 0
        )
        if should_log_trajectory:
            self.recording.log(
                "world/trajectory",
                rr.LineStrips3D([list(self._trajectory)]),
            )

    def _log_pinhole(
        self,
        fx: float,
        fy: float,
        cx: float,
        cy: float,
        width: int,
        height: int,
    ) -> None:
        """Log exact ARKit pinhole calibration at the current time."""
        self.recording.log(
            "world/camera/pinhole",
            rr.Pinhole(
                image_from_camera=[
                    [fx, 0.0, cx],
                    [0.0, fy, cy],
                    [0.0, 0.0, 1.0],
                ],
                resolution=[width, height],
                camera_xyz=rr.ViewCoordinates.RUB,
                image_plane_distance=0.3,
            ),
        )

    def replay_static_state(self) -> None:
        """Re-log world coordinates and the latest pinhole for a late joiner."""
        with self._lock:
            latest_pinhole: tuple[float, float, float, float, int, int] | None = (
                self._latest_pinhole
            )
            if latest_pinhole is None:
                return
            self.recording.set_time("video", duration=self._latest_time_seconds)
            self.recording.log(
                "world",
                rr.ViewCoordinates.RIGHT_HAND_Y_UP,
                static=True,
            )
            fx: float
            fy: float
            cx: float
            cy: float
            width: int
            height: int
            fx, fy, cx, cy, width, height = latest_pinhole
            self._log_pinhole(fx, fy, cx, cy, width, height)

    def drain(self) -> bytes:
        """Read currently buffered RRD bytes without blocking.

        Returns:
            Buffered RRD data, or empty bytes when no data is available.
        """
        with self._lock:
            chunk: bytes | None = self.stream.read()
        return b"" if chunk is None else chunk

    def log_status(self, message: str) -> None:
        """Log a status message at the latest video timeline position.

        Args:
            message: Human-readable status text.
        """
        with self._lock:
            self.recording.set_time("video", duration=self._latest_time_seconds)
            self.recording.log("status", rr.TextLog(message))
