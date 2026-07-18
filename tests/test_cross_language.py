"""Cross-language protobuf compatibility against committed Swift fixtures.

The canonical values live in tests/fixtures/generate_python_fixtures.py and
must match StreamCoreTests/CrossLanguageTests.swift. The Swift fixtures are
written by `IPHONE_RERUN_WRITE_FIXTURE=1 swift test` (macOS) and committed.
"""

import sys
from pathlib import Path

import pytest

from iphone_rerun.v1 import control_pb2, video_pb2

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from generate_python_fixtures import (  # noqa: E402
    INT64_MAX,
    UINT64_MAX,
    canonical_node_hello,
    canonical_video_sample,
)

FIXTURE_DIR: Path = Path(__file__).parent / "fixtures" / "v1"


def load_fixture(name: str) -> bytes:
    """Read one committed fixture.

    Args:
        name: Fixture file name.

    Returns:
        Raw serialized protobuf bytes.
    """
    path: Path = FIXTURE_DIR / name
    if not path.exists():
        pytest.fail(f"missing committed fixture {path}; regenerate and commit it")
    return path.read_bytes()


def test_python_fixture_round_trips() -> None:
    sample: video_pb2.VideoSample = video_pb2.VideoSample()
    sample.ParseFromString(load_fixture("video_sample.python.binpb"))
    assert sample == canonical_video_sample()


def test_swift_encoded_video_sample_decodes_to_canonical_values() -> None:
    sample: video_pb2.VideoSample = video_pb2.VideoSample()
    sample.ParseFromString(load_fixture("video_sample.swift.binpb"))
    assert sample.identity.node_id == "node-α"
    assert sample.identity.stream_id == "video/ultrawide"
    assert sample.identity.session_id == "sess-0123456789abcdef"
    assert sample.identity.stream_epoch == 3
    assert sample.identity.sequence == UINT64_MAX
    assert sample.identity.capture_id == 42
    assert sample.identity.source_timestamp_ns == -123_456_789
    assert sample.identity.clock_domain_id == "mach_absolute"
    assert sample.keyframe is True
    assert sample.codec_config_id == 7
    assert sample.send_timestamp_ns == INT64_MAX
    assert sample.payload == bytes([0x00, 0x00, 0x00, 0x01, 0x65, 0xFF])
    assert sample == canonical_video_sample()


def test_swift_encoded_node_hello_decodes_to_canonical_values() -> None:
    message: control_pb2.NodeMessage = control_pb2.NodeMessage()
    message.ParseFromString(load_fixture("node_hello.swift.binpb"))
    assert message.WhichOneof("msg") == "hello"
    assert message.hello.protocol_version == control_pb2.PROTOCOL_VERSION_1
    assert message.hello.node_id == "node-α"
    assert message.hello.model == "iPhone13,1"
    assert message.hello.camera == "rear-ultra-wide"
    assert message == canonical_node_hello()
