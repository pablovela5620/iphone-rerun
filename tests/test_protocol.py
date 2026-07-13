"""Tests for the iPhone ingest wire protocol."""

import struct

import pytest

from iphone_rerun.protocol import (
    FrameParser,
    Hello,
    MAX_PAYLOAD_LENGTH,
    ProtocolError,
    VideoSample,
    encode_hello,
    encode_video_sample,
)


def test_hello_roundtrip_preserves_informational_fields() -> None:
    """An encoded hello round-trips through the incremental parser."""
    encoded: bytes = encode_hello(
        device_id="phone-1",
        model="iPhone 17 Pro",
        camera="back-wide",
    )

    messages: list[Hello] = FrameParser().feed(encoded)

    assert messages == [
        Hello(
            device_id="phone-1",
            model="iPhone 17 Pro",
            camera="back-wide",
        )
    ]


def test_video_sample_roundtrip() -> None:
    """An encoded video sample retains metadata and payload."""
    encoded: bytes = encode_video_sample(
        device_id="phone-1",
        pts_ns=123_456_789,
        keyframe=True,
        payload=b"encoded-video",
    )

    messages: list[Hello | VideoSample] = FrameParser().feed(encoded)

    assert messages == [
        VideoSample(
            device_id="phone-1",
            pts_ns=123_456_789,
            keyframe=True,
            payload=b"encoded-video",
        )
    ]


def test_parser_accepts_one_byte_at_a_time() -> None:
    """Arbitrarily small TCP reads do not lose parser state."""
    encoded: bytes = encode_video_sample("phone-1", 42, False, b"abc")
    parser: FrameParser = FrameParser()
    messages: list[Hello | VideoSample] = []

    byte: int
    for byte in encoded:
        chunk: bytes = bytes([byte])
        messages.extend(parser.feed(chunk))

    assert messages == [VideoSample("phone-1", 42, False, b"abc")]


def test_parser_returns_multiple_messages_from_one_chunk() -> None:
    """Coalesced TCP reads yield every complete message in order."""
    hello: bytes = encode_hello("phone-1")
    sample: bytes = encode_video_sample("phone-1", 42, True, b"frame")

    messages: list[Hello | VideoSample] = FrameParser().feed(hello + sample)

    assert messages == [
        Hello("phone-1"),
        VideoSample("phone-1", 42, True, b"frame"),
    ]


@pytest.mark.parametrize("boundary_name", ["header_length", "header", "payload_length"])
def test_message_split_at_each_field_boundary(boundary_name: str) -> None:
    """A read boundary between any two wire fields is handled."""
    encoded: bytes = encode_video_sample("phone-1", 42, False, b"payload")
    header_length: int = struct.unpack(">I", encoded[:4])[0]
    boundaries: dict[str, int] = {
        "header_length": 4,
        "header": 4 + header_length,
        "payload_length": 4 + header_length + 4,
    }
    boundary: int = boundaries[boundary_name]
    parser: FrameParser = FrameParser()

    first_messages: list[Hello | VideoSample] = parser.feed(encoded[:boundary])
    second_messages: list[Hello | VideoSample] = parser.feed(encoded[boundary:])

    assert first_messages == []
    assert second_messages == [VideoSample("phone-1", 42, False, b"payload")]


def test_payload_size_mismatch_is_rejected() -> None:
    """The redundant JSON payload size must match the binary length."""
    encoded: bytes = encode_video_sample("phone-1", 42, False, b"abc")
    mismatched: bytes = encoded.replace(b'"payload_size":3', b'"payload_size":4')

    with pytest.raises(ProtocolError, match="payload_size"):
        FrameParser().feed(mismatched)


def test_bad_protocol_version_is_rejected() -> None:
    """Only wire protocol version one is accepted."""
    encoded: bytes = encode_hello("phone-1")
    wrong_version: bytes = encoded.replace(b'"version":1', b'"version":2')

    with pytest.raises(ProtocolError, match="version"):
        FrameParser().feed(wrong_version)


def test_oversized_payload_is_rejected_before_buffering_payload() -> None:
    """The parser rejects an excessive declared payload immediately."""
    hello: bytes = encode_hello("phone-1")
    header_length: int = struct.unpack(">I", hello[:4])[0]
    payload_length_offset: int = 4 + header_length
    oversized: bytes = (
        hello[:payload_length_offset] + struct.pack(">I", MAX_PAYLOAD_LENGTH + 1)
    )

    with pytest.raises(ProtocolError, match="payload length"):
        FrameParser().feed(oversized)
