"""Non-blocking latest-frame H.264 tap tests."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import time

import av
import numpy as np

from iphone_rerun.apriltag.frames import DecodedVideoFrame, IncrementalH264Decoder, LatestFrameTap
from iphone_rerun.samples import VideoSampleEvent
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples
from support import event, generate_test_h264_samples


def test_frame_tap_is_offloaded_and_replaces_only_decoded_callback_work() -> None:
    """Offers stay nonblocking while all inputs decode and callbacks keep the latest."""
    decode_started: Event = Event()
    release_decode: Event = Event()
    emitted_capture_ids: list[int] = []

    class BlockingDecoder:
        def decode(self, sample: VideoSampleEvent) -> list[DecodedVideoFrame]:
            if sample.capture_id == 1:
                decode_started.set()
                assert release_decode.wait(timeout=2.0)
            return [
                DecodedVideoFrame(
                    node_id=sample.node_id,
                    stream_id=sample.stream_id,
                    session_id=sample.session_id,
                    control_generation=sample.control_generation,
                    stream_epoch=sample.stream_epoch,
                    capture_id=sample.capture_id,
                    source_timestamp_ns=sample.source_timestamp_ns,
                    gray_hw=np.full((2, 2), sample.capture_id, dtype=np.uint8),
                )
            ]

    samples = generate_test_h264_samples()
    base: VideoSampleEvent = event(samples[0], epoch=1, timestamp_ns=1_000_000_000)
    executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=1)
    tap: LatestFrameTap = LatestFrameTap(
        decoder=BlockingDecoder(),
        executor=executor,
        on_frame=lambda frame: emitted_capture_ids.append(frame.capture_id),
        sample_interval_seconds=0.0,
    )
    try:
        tap.offer(base)
        assert decode_started.wait(timeout=1.0)
        started_at: float = time.monotonic()
        tap.offer(replace(base, sequence=2, capture_id=2, source_timestamp_ns=1_100_000_000))
        tap.offer(replace(base, sequence=3, capture_id=3, source_timestamp_ns=1_200_000_000))
        assert time.monotonic() - started_at < 0.05
        release_decode.set()
        assert tap.wait_idle(timeout=2.0)
    finally:
        executor.shutdown(wait=True)

    assert emitted_capture_ids == [3]
    assert tap.stats().offered == 3
    assert tap.stats().decoded == 3
    assert tap.stats().dropped == 2


def test_frame_tap_samples_decoded_frames_at_configured_rate() -> None:
    """Decoder state may advance at full rate while callbacks remain low-rate."""
    class ImmediateDecoder:
        def decode(self, sample: VideoSampleEvent) -> list[DecodedVideoFrame]:
            return [
                DecodedVideoFrame(
                    node_id=sample.node_id,
                    stream_id=sample.stream_id,
                    session_id=sample.session_id,
                    control_generation=sample.control_generation,
                    stream_epoch=sample.stream_epoch,
                    capture_id=sample.capture_id,
                    source_timestamp_ns=sample.source_timestamp_ns,
                    gray_hw=np.zeros((2, 2), dtype=np.uint8),
                )
            ]

    samples = generate_test_h264_samples()
    base: VideoSampleEvent = event(samples[0], epoch=1, timestamp_ns=1_000_000_000)
    emitted: list[int] = []
    executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=1)
    tap: LatestFrameTap = LatestFrameTap(
        decoder=ImmediateDecoder(),
        executor=executor,
        on_frame=lambda frame: emitted.append(frame.source_timestamp_ns),
        sample_interval_seconds=0.5,
    )
    try:
        for index, timestamp_ns in enumerate((1_000_000_000, 1_200_000_000, 1_500_000_000), start=1):
            tap.offer(replace(base, sequence=index, capture_id=index, source_timestamp_ns=timestamp_ns))
            assert tap.wait_idle(timeout=1.0)
    finally:
        executor.shutdown(wait=True)

    assert emitted == [1_000_000_000, 1_500_000_000]


def test_incremental_decoder_returns_grayscale_source_timed_frames() -> None:
    """Real Annex-B access units decode incrementally without a container."""
    decoder: IncrementalH264Decoder = IncrementalH264Decoder()
    decoded: list[DecodedVideoFrame] = []
    for index, sample in enumerate(generate_test_h264_samples(), start=1):
        decoded.extend(decoder.decode(replace(event(sample, epoch=1, timestamp_ns=sample.pts_ns), capture_id=index)))

    assert decoded
    assert decoded[0].gray_hw.shape == (96, 160)
    assert decoded[0].gray_hw.dtype == np.uint8
    assert decoded[0].source_timestamp_ns >= 0


def test_frame_tap_decodes_every_dependent_access_unit_before_latest_wins() -> None:
    """Slow detection cannot drop reference frames from an incremental H.264 stream."""
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160,
        height=96,
        fps=30,
        duration_seconds=2.2,
    )
    emitted: list[int] = []

    def slow_detection(frame: DecodedVideoFrame) -> None:
        emitted.append(frame.source_timestamp_ns)
        time.sleep(0.1)

    executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=2)
    tap: LatestFrameTap = LatestFrameTap(
        decoder=IncrementalH264Decoder(),
        executor=executor,
        on_frame=slow_detection,
        sample_interval_seconds=0.5,
    )
    try:
        started_at: float = time.monotonic()
        for index, sample in enumerate(samples, start=1):
            tap.offer(
                replace(
                    event(sample, epoch=1, timestamp_ns=sample.pts_ns),
                    sequence=index,
                    capture_id=index,
                )
            )
            deadline: float = started_at + index / 30.0
            time.sleep(max(0.0, deadline - time.monotonic()))
        assert tap.wait_idle(timeout=5.0)
    finally:
        executor.shutdown(wait=True)

    stats = tap.stats()
    assert stats.offered == len(samples)
    assert stats.decoded == len(samples)
    assert stats.emitted >= 4


def test_repeated_invalid_data_is_counted_and_warned_once_before_first_decode() -> None:
    """Persistent invalid access units are visible without warning on every packet."""
    class InvalidDecoder:
        def decode(self, _sample: VideoSampleEvent) -> list[DecodedVideoFrame]:
            raise av.error.InvalidDataError(1, "invalid H.264")

    sample_data: list[SyntheticSample] = generate_test_h264_samples()
    base: VideoSampleEvent = event(sample_data[0], epoch=1, timestamp_ns=1_000_000_000)
    warnings: list[Exception] = []
    executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=1)
    tap: LatestFrameTap = LatestFrameTap(
        decoder=InvalidDecoder(),
        executor=executor,
        on_frame=lambda _frame: None,
        on_error=warnings.append,
    )
    try:
        for index in range(1, 7):
            tap.offer(replace(base, sequence=index, capture_id=index))
        assert tap.wait_idle(timeout=2.0)
    finally:
        executor.shutdown(wait=True)

    stats = tap.stats()
    assert stats.invalid_data_errors == 6
    assert stats.errors == 6
    assert stats.decoded == 0
    assert len(warnings) == 1
