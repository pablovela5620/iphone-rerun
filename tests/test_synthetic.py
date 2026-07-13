"""Tests for the synthetic Annex-B H.264 source."""

from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples


def _contains_sps(data: bytes) -> bool:
    """Return whether Annex-B bytes contain an SPS NAL unit.

    Args:
        data: Encoded Annex-B access unit.

    Returns:
        Whether an SPS start code and NAL header are present.
    """
    start_codes: tuple[bytes, ...] = (b"\x00\x00\x00\x01", b"\x00\x00\x01")
    offset: int
    for offset in range(len(data)):
        start_code: bytes
        for start_code in start_codes:
            header_offset: int = offset + len(start_code)
            if data.startswith(start_code, offset) and header_offset < len(data):
                if data[header_offset] & 0x1F == 7:
                    return True
    return False


def test_generated_video_is_timed_annex_b_with_self_describing_keyframes() -> None:
    """Synthetic output is paced and each keyframe carries an in-band SPS."""
    fps: int = 12
    duration_seconds: float = 1.0
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160,
        height=96,
        fps=fps,
        duration_seconds=duration_seconds,
    )

    assert samples[0].keyframe is True
    keyframes: list[SyntheticSample] = [sample for sample in samples if sample.keyframe]
    assert all(
        sample.data.startswith((b"\x00\x00\x00\x01", b"\x00\x00\x01"))
        for sample in keyframes
    )
    assert all(_contains_sps(sample.data) for sample in keyframes)
    assert all(
        previous.pts_ns < current.pts_ns
        for previous, current in zip(samples, samples[1:], strict=False)
    )
    assert abs(len(samples) - round(fps * duration_seconds)) <= 1
