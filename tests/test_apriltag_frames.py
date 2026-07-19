"""Non-blocking latest-frame H.264 tap tests."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import time

import numpy as np

from iphone_rerun.apriltag.frames import DecodedVideoFrame, IncrementalH264Decoder, LatestFrameTap
from iphone_rerun.samples import VideoSampleEvent
from support import event, generate_test_h264_samples


def test_frame_tap_is_offloaded_and_replaces_pending_work_with_latest() -> None:
    """A blocked worker never blocks offer, and pending input remains size one."""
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

    assert emitted_capture_ids == [1, 3]
    assert tap.stats().offered == 3
    assert tap.stats().dropped == 1


def test_frame_tap_samples_decoded_frames_at_configured_rate() -> None:
    """Decoder state may advance at full rate while callbacks remain low-rate."""
    class ImmediateDecoder:
        def decode(self, sample: VideoSampleEvent) -> list[DecodedVideoFrame]:
            return [
                DecodedVideoFrame(
                    node_id=sample.node_id,
                    stream_id=sample.stream_id,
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
