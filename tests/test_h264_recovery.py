"""Decoder recovery guarantees of the synthetic Annex-B stream."""

import av

from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples


def annex_b_nal_types(data: bytes) -> list[int]:
    """Return H.264 NAL unit types from Annex-B access-unit bytes."""
    types: list[int] = []
    index: int = 0
    while index < len(data) - 3:
        start_length: int = 0
        if data.startswith(b"\x00\x00\x00\x01", index):
            start_length = 4
        elif data.startswith(b"\x00\x00\x01", index):
            start_length = 3
        if start_length:
            header_index: int = index + start_length
            if header_index < len(data):
                types.append(data[header_index] & 0x1F)
            index = header_index + 1
        else:
            index += 1
    return types


def test_every_keyframe_has_sps_and_pps_before_idr() -> None:
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=12, duration_seconds=3.0
    )
    keyframe: SyntheticSample
    for keyframe in (sample for sample in samples if sample.keyframe):
        nal_types: list[int] = annex_b_nal_types(keyframe.data)
        assert 7 in nal_types
        assert 8 in nal_types
        assert 5 in nal_types
        assert nal_types.index(7) < nal_types.index(5)
        assert nal_types.index(8) < nal_types.index(5)


def test_live_decoder_recovers_no_later_than_next_idr_after_drop() -> None:
    samples: list[SyntheticSample] = generate_h264_samples(
        width=160, height=96, fps=12, duration_seconds=3.0
    )
    next_idr_index: int = next(
        index for index, sample in enumerate(samples[8:], start=8) if sample.keyframe
    )
    decoder: av.CodecContext = av.CodecContext.create("h264", "r")
    decoded_before_drop: int = 0
    for sample in samples[:6]:
        decoded_before_drop += len(decoder.decode(av.Packet(sample.data)))
    assert decoded_before_drop > 0

    first_recovered_index: int | None = None
    for index, sample in enumerate(samples[12:], start=12):
        try:
            frames: list[av.VideoFrame] = decoder.decode(av.Packet(sample.data))
        except av.error.InvalidDataError:
            frames = []
        if frames and index >= next_idr_index:
            first_recovered_index = index
            break
    assert first_recovered_index is not None
    assert first_recovered_index <= next_idr_index + 1
