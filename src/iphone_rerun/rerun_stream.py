"""Thread-safe bridge from ingest samples to a Rerun binary stream."""

from _thread import LockType
from dataclasses import dataclass
from threading import Lock
from typing import Self
from uuid import uuid4

import rerun as rr
from rerun.recording_stream import BinaryStream

from iphone_rerun.protocol import VideoSample


@dataclass(slots=True)
class VideoLogger:
    """Log H.264 samples and expose their serialized RRD bytes."""

    application_id: str
    """Rerun application identifier shared by every capture session."""
    recording: rr.RecordingStream
    """Recording receiving video and status archetypes."""
    stream: BinaryStream
    """In-memory binary sink used by the embedded viewer."""
    _lock: LockType
    """Lock serializing the ingest producer and viewer consumer."""
    _device_id: str | None = None
    """Device whose presentation timestamp currently defines the time base."""
    _base_pts_ns: int | None = None
    """First presentation timestamp observed for the current device."""
    _latest_time_seconds: float = 0.0
    """Latest normalized video timeline position in seconds."""
    _last_calibration: tuple[
        tuple[int, int, int, int], tuple[int, int]
    ] | None = None
    """Whole-pixel-rounded intrinsics and resolution last logged as a Pinhole.

    Rounded because ARKit autofocus jitters fx/fy by sub-pixel amounts every
    frame; exact comparison would re-log the Pinhole on nearly every sample.
    """
    _last_pinhole: tuple[float, float, float, float, int, int] | None = None
    """Exact fx, fy, cx, cy, width, height last logged, for late-join replay."""

    @classmethod
    def create(cls, application_id: str) -> Self:
        """Create a recording backed by a readable binary stream.

        Args:
            application_id: Rerun application identifier.

        Returns:
            Ready-to-use video logger.
        """
        recording: rr.RecordingStream = rr.RecordingStream(
            application_id=application_id,
            recording_id=uuid4().hex,
        )
        stream: BinaryStream = recording.binary_stream()
        return cls(
            application_id=application_id,
            recording=recording,
            stream=stream,
            _lock=Lock(),
        )

    def begin_recording(self) -> None:
        """Start a fresh recording for a new capture session.

        Each phone connection gets its own recording id, so a reconnect or
        mode switch appears in the viewer as a new recording instead of
        appending into the previous session's timeline. Resets the time
        base and cached calibration; any undrained tail of the previous
        recording is discarded.
        """
        with self._lock:
            self.recording = rr.RecordingStream(
                application_id=self.application_id,
                recording_id=uuid4().hex,
            )
            self.stream = self.recording.binary_stream()
            self._device_id = None
            self._base_pts_ns = None
            self._latest_time_seconds = 0.0
            self._last_calibration = None
            self._last_pinhole = None

    def log_sample(self, sample: VideoSample) -> None:
        """Log one H.264 access unit at its normalized presentation time.

        Args:
            sample: Ingest sample containing Annex-B H.264 bytes.
        """
        with self._lock:
            if sample.device_id != self._device_id:
                self._device_id = sample.device_id
                self._base_pts_ns = sample.pts_ns
                self._last_calibration = None
            relative_pts_ns: int = sample.pts_ns - self._base_pts_ns
            relative_seconds: float = relative_pts_ns / 1_000_000_000.0
            self._latest_time_seconds = relative_seconds
            self.recording.set_time("video", duration=relative_seconds)
            if sample.pose is not None:
                if self._last_calibration is None:
                    self.recording.log(
                        "world",
                        rr.ViewCoordinates.RIGHT_HAND_Y_UP,
                        static=True,
                    )
                self.recording.log(
                    "world/camera",
                    rr.Transform3D(
                        translation=sample.pose.translation,
                        quaternion=rr.Quaternion(
                            xyzw=list(sample.pose.quaternion_xyzw)
                        ),
                    ),
                )
                fx_i: int
                fy_i: int
                cx_i: int
                cy_i: int
                fx_i, fy_i, cx_i, cy_i = (
                    round(value) for value in sample.pose.intrinsics_fx_fy_cx_cy
                )
                calibration: tuple[tuple[int, int, int, int], tuple[int, int]] = (
                    (fx_i, fy_i, cx_i, cy_i),
                    sample.pose.resolution_wh,
                )
                if calibration != self._last_calibration:
                    fx: float = sample.pose.intrinsics_fx_fy_cx_cy[0]
                    fy: float = sample.pose.intrinsics_fx_fy_cx_cy[1]
                    cx: float = sample.pose.intrinsics_fx_fy_cx_cy[2]
                    cy: float = sample.pose.intrinsics_fx_fy_cx_cy[3]
                    width: int = sample.pose.resolution_wh[0]
                    height: int = sample.pose.resolution_wh[1]
                    self._log_pinhole(fx, fy, cx, cy, width, height)
                    self._last_calibration = calibration
                    self._last_pinhole = (fx, fy, cx, cy, width, height)
                self.recording.log(
                    "world/camera/pinhole/video",
                    rr.VideoStream(
                        codec=rr.VideoCodec.H264,
                        sample=sample.payload,
                        is_keyframe=sample.keyframe,
                    ),
                )
                return
            self.recording.log(
                f"video/{sample.device_id}",
                rr.VideoStream(
                    codec=rr.VideoCodec.H264,
                    sample=sample.payload,
                    is_keyframe=sample.keyframe,
                ),
            )

    def _log_pinhole(
        self, fx: float, fy: float, cx: float, cy: float, width: int, height: int
    ) -> None:
        """Log the camera calibration archetype; caller holds the lock.

        Args:
            fx: Horizontal focal length in pixels.
            fy: Vertical focal length in pixels.
            cx: Principal point x in pixels.
            cy: Principal point y in pixels.
            width: Capture width in pixels.
            height: Capture height in pixels.
        """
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
        """Re-log world coordinates and the latest Pinhole for late joiners.

        A viewer subscribing mid-stream only receives chunks logged from
        that moment on; without this replay it would get transforms and
        video but never the calibration needed to render the posed camera.
        No-op before any posed sample has been logged.
        """
        with self._lock:
            if self._last_pinhole is None:
                return
            self.recording.set_time("video", duration=self._latest_time_seconds)
            self.recording.log("world", rr.ViewCoordinates.RIGHT_HAND_Y_UP, static=True)
            fx, fy, cx, cy, width, height = self._last_pinhole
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
