"""Tests for logging ingest samples into a Rerun binary stream."""

from iphone_rerun.protocol import VideoSample
from iphone_rerun.rerun_stream import VideoLogger
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples


def test_video_samples_produce_incremental_rrd_bytes() -> None:
    """The first normalized sample and later samples emit stream chunks."""
    encoded: list[SyntheticSample] = generate_h264_samples(
        width=160,
        height=96,
        fps=4,
        duration_seconds=0.5,
    )
    logger: VideoLogger = VideoLogger.create(application_id="iphone-rerun-test")
    first: SyntheticSample = encoded[0]
    logger.log_sample(
        VideoSample(
            device_id="synthetic-cam",
            pts_ns=first.pts_ns,
            keyframe=first.keyframe,
            payload=first.data,
        )
    )
    first_chunk: bytes = logger.drain()

    second: SyntheticSample = encoded[1]
    logger.log_sample(
        VideoSample(
            device_id="synthetic-cam",
            pts_ns=second.pts_ns,
            keyframe=second.keyframe,
            payload=second.data,
        )
    )
    second_chunk: bytes = logger.drain()

    assert first_chunk
    assert second_chunk
    assert len(first_chunk + second_chunk) > len(first_chunk)
