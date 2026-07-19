"""Incremental H.264 decoding behind a latest-frame-wins executor tap."""

import concurrent.futures
from _thread import LockType
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from threading import Event, Lock
from time import monotonic
from typing import Final, Protocol, runtime_checkable

import av
from beartype.roar import BeartypeException
import numpy as np
from jaxtyping import UInt8
from numpy import ndarray

from iphone_rerun.samples import VideoSampleEvent

DECODE_WARNING_THRESHOLD: Final[int] = 3
"""Consecutive invalid packets required before warning without decoded output."""
DECODE_WARNING_INTERVAL_SECONDS: Final[float] = 30.0
"""Minimum interval between persistent invalid-data warnings."""


@dataclass(frozen=True, slots=True)
class DecodedVideoFrame:
    """One decoded grayscale frame retaining source identity and time."""

    node_id: str
    """Stable phone identity."""
    stream_id: str
    """Logical source lens stream."""
    session_id: str
    """Coordinator session owning the frame."""
    control_generation: int
    """Control connection generation that admitted the frame."""
    stream_epoch: int
    """Capture epoch owning the frame."""
    capture_id: int
    """Capture association identifier."""
    source_timestamp_ns: int
    """Node-clock frame timestamp."""
    gray_hw: UInt8[ndarray, "height width"]
    """Decoded uint8 grayscale pixels."""


@runtime_checkable
class FrameDecoder(Protocol):
    """Incremental decoder accepted by the executor tap."""

    def decode(self, sample: VideoSampleEvent) -> list[DecodedVideoFrame]:
        """Decode zero or more frames from one H.264 access unit."""


@dataclass(frozen=True, slots=True)
class DecoderStats:
    """Detached incremental decoder outcome counters."""

    decoded: int
    """Frames returned by the decoder."""
    invalid_data_errors: int
    """PyAV invalid-data failures raised while feeding packets."""


@dataclass(slots=True)
class IncrementalH264Decoder:
    """Per-stream PyAV decoder reset by stream epoch or codec configuration."""

    _decoder: av.CodecContext | None = None
    """Current incremental codec context."""
    _decoder_key: tuple[str, int, int, int] | None = None
    """Session, Control generation, epoch, and codec configuration owning the context."""
    _decoded_frames: int = 0
    """Frames successfully returned across decoder resets."""
    _invalid_data_errors: int = 0
    """Invalid-data failures observed across decoder resets."""

    def decode(self, sample: VideoSampleEvent) -> list[DecodedVideoFrame]:
        """Feed one Annex-B access unit and return available grayscale frames."""
        decoder_key: tuple[str, int, int, int] = (
            sample.session_id,
            sample.control_generation,
            sample.stream_epoch,
            sample.codec_config_id,
        )
        if self._decoder is None or decoder_key != self._decoder_key:
            self._decoder = av.CodecContext.create("h264", "r")
            self._decoder_key = decoder_key
        packet: av.Packet = av.Packet(sample.payload)
        packet.pts = sample.source_timestamp_ns
        packet.dts = sample.source_timestamp_ns
        packet.time_base = Fraction(1, 1_000_000_000)
        try:
            frames: list[av.VideoFrame] = self._decoder.decode(packet)
        except av.error.InvalidDataError:
            self._invalid_data_errors += 1
            raise
        self._decoded_frames += len(frames)
        decoded: list[DecodedVideoFrame] = []
        for frame in frames:
            timestamp_ns: int = sample.source_timestamp_ns
            if frame.pts is not None and frame.time_base is not None:
                timestamp_ns = round(frame.pts * frame.time_base * 1_000_000_000)
            gray_hw: UInt8[ndarray, "height width"] = frame.to_ndarray(format="gray")
            decoded.append(
                DecodedVideoFrame(
                    node_id=sample.node_id,
                    stream_id=sample.stream_id,
                    session_id=sample.session_id,
                    control_generation=sample.control_generation,
                    stream_epoch=sample.stream_epoch,
                    capture_id=sample.capture_id,
                    source_timestamp_ns=timestamp_ns,
                    gray_hw=gray_hw,
                )
            )
        return decoded

    def stats(self) -> DecoderStats:
        """Return detached decode and invalid-data counters."""
        return DecoderStats(
            decoded=self._decoded_frames,
            invalid_data_errors=self._invalid_data_errors,
        )


@dataclass(frozen=True, slots=True)
class FrameTapStats:
    """Detached latest-frame backpressure and output counters."""

    offered: int
    """Input access units offered by the logging path."""
    dropped: int
    """Decoded callback candidates replaced by a newer decoded frame."""
    decoded: int
    """Frames returned by the incremental decoder."""
    emitted: int
    """Frames admitted by the low-rate sampler."""
    errors: int
    """Decoder or callback failures contained by the worker."""
    invalid_data_errors: int
    """Invalid H.264 access units contained by the ordered decode stage."""


@dataclass(slots=True)
class LatestFrameTap:
    """Ordered decode followed by a size-one decoded-frame callback handoff."""

    decoder: FrameDecoder
    """Incremental decoder used only by the executor worker."""
    executor: concurrent.futures.Executor
    """Executor keeping decode and downstream processing off the logging path."""
    on_frame: Callable[[DecodedVideoFrame], None]
    """Worker-thread callback for sampled decoded frames."""
    sample_interval_seconds: float = 0.5
    """Minimum node-clock interval between emitted frames."""
    on_error: Callable[[Exception], None] | None = None
    """Optional worker failure observer."""
    _lock: LockType = field(default_factory=Lock)
    """Small state lock never held during decode or callbacks."""
    _idle: Event = field(default_factory=Event)
    """Signals that no worker or pending sample remains."""
    _samples: deque[VideoSampleEvent] = field(default_factory=deque)
    """Every compressed access unit waiting for ordered decode."""
    _pending_frame: DecodedVideoFrame | None = None
    """Latest sampled decoded frame waiting for the callback worker."""
    _decode_running: bool = False
    """Whether one executor worker owns ordered compressed decode."""
    _callback_running: bool = False
    """Whether one executor worker owns decoded-frame callbacks."""
    _retired: bool = False
    """Whether this tap rejects new work after run transition or freeze."""
    _last_emitted_key: tuple[int, int] | None = None
    """Last emitted epoch and node timestamp."""
    _offered: int = 0
    """Mutable offered counter guarded by ``_lock``."""
    _dropped: int = 0
    """Mutable dropped counter guarded by ``_lock``."""
    _decoded: int = 0
    """Mutable decoded counter guarded by ``_lock``."""
    _emitted: int = 0
    """Mutable emitted counter guarded by ``_lock``."""
    _errors: int = 0
    """Mutable worker-error counter guarded by ``_lock``."""
    _invalid_data_errors: int = 0
    """Mutable invalid-data counter guarded by ``_lock``."""
    _consecutive_invalid_data_errors: int = 0
    """Invalid-data failures since the latest successful decoded frame."""
    _last_decode_warning_monotonic: float | None = None
    """Time of the latest persistent-decode warning."""

    def __post_init__(self) -> None:
        """Validate the sample rate and mark a new tap idle."""
        if self.sample_interval_seconds < 0.0:
            raise ValueError("sample_interval_seconds must be non-negative")
        self._idle.set()

    def offer(self, sample: VideoSampleEvent) -> None:
        """Offer an access unit in constant time without decoding inline."""
        with self._lock:
            if self._retired:
                return
            self._offered += 1
            self._samples.append(sample)
            self._idle.clear()
            if self._decode_running:
                return
            self._decode_running = True
            self.executor.submit(self._drain_decode)

    def retire(self) -> None:
        """Stop accepting work and discard queued callback work."""
        with self._lock:
            self._retired = True
            self._samples.clear()
            self._pending_frame = None
            self._set_idle_if_drained()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until all currently offered work has drained."""
        return self._idle.wait(timeout=timeout)

    def stats(self) -> FrameTapStats:
        """Return detached backpressure and decode counters."""
        with self._lock:
            return FrameTapStats(
                offered=self._offered,
                dropped=self._dropped,
                decoded=self._decoded,
                emitted=self._emitted,
                errors=self._errors,
                invalid_data_errors=self._invalid_data_errors,
            )

    def _drain_decode(self) -> None:
        """Feed every queued compressed access unit to one decoder in order."""
        while True:
            with self._lock:
                if not self._samples:
                    self._decode_running = False
                    self._set_idle_if_drained()
                    return
                sample: VideoSampleEvent = self._samples.popleft()
            try:
                frames: list[DecodedVideoFrame] = self.decoder.decode(sample)
                with self._lock:
                    self._decoded += len(frames)
                    if frames:
                        self._consecutive_invalid_data_errors = 0
                for frame in frames:
                    if not self._should_emit(frame):
                        continue
                    self._offer_decoded(frame)
            except BeartypeException:
                raise
            except av.error.InvalidDataError as error:
                self._report_invalid_data(error)
            except Exception as error:
                self._report_error(error)

    def _report_invalid_data(self, error: av.error.InvalidDataError) -> None:
        """Count invalid input and rate-limit warnings before any decoded output."""
        warning: RuntimeError | None = None
        with self._lock:
            self._errors += 1
            self._invalid_data_errors += 1
            self._consecutive_invalid_data_errors += 1
            now: float = monotonic()
            warning_due: bool = (
                self._decoded == 0
                and self._consecutive_invalid_data_errors >= DECODE_WARNING_THRESHOLD
                and (
                    self._last_decode_warning_monotonic is None
                    or now - self._last_decode_warning_monotonic
                    >= DECODE_WARNING_INTERVAL_SECONDS
                )
            )
            if warning_due:
                self._last_decode_warning_monotonic = now
                warning = RuntimeError(
                    "H.264 decode repeatedly failed before producing a frame "
                    f"({self._invalid_data_errors} invalid packets): {error}"
                )
        if warning is not None and self.on_error is not None:
            self.on_error(warning)

    def _offer_decoded(self, frame: DecodedVideoFrame) -> None:
        """Apply latest-wins only after ordered incremental decoding."""
        with self._lock:
            if self._retired:
                return
            if self._pending_frame is not None:
                self._dropped += 1
            self._pending_frame = frame
            self._idle.clear()
            if self._callback_running:
                return
            self._callback_running = True
            self.executor.submit(self._drain_callbacks)

    def _drain_callbacks(self) -> None:
        """Invoke detection callbacks from a size-one decoded-frame handoff."""
        while True:
            with self._lock:
                frame: DecodedVideoFrame | None = self._pending_frame
                self._pending_frame = None
                if frame is None:
                    self._callback_running = False
                    self._set_idle_if_drained()
                    return
            try:
                self.on_frame(frame)
                with self._lock:
                    self._emitted += 1
            except BeartypeException:
                raise
            except Exception as error:
                self._report_error(error)

    def _report_error(self, error: Exception) -> None:
        """Count and report one contained decode or callback failure."""
        with self._lock:
            self._errors += 1
        if self.on_error is not None:
            self.on_error(error)

    def _set_idle_if_drained(self) -> None:
        """Set the idle event when neither stage owns or queues work."""
        if (
            not self._decode_running
            and not self._callback_running
            and not self._samples
            and self._pending_frame is None
        ):
            self._idle.set()

    def _should_emit(self, frame: DecodedVideoFrame) -> bool:
        """Apply the node-clock low-rate sampling interval."""
        interval_ns: int = round(self.sample_interval_seconds * 1_000_000_000.0)
        with self._lock:
            previous: tuple[int, int] | None = self._last_emitted_key
            current: tuple[int, int] = (frame.stream_epoch, frame.source_timestamp_ns)
            if (
                previous is not None
                and current[0] == previous[0]
                and current[1] >= previous[1]
                and current[1] - previous[1] < interval_ns
            ):
                return False
            self._last_emitted_key = current
            return True
