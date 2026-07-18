"""Write the Python-encoded cross-language protobuf fixtures.

Run from the repo root after any proto change:

    pixi run python tests/fixtures/generate_python_fixtures.py

The Swift test suite decodes these bytes and asserts the canonical values in
CANONICAL_* below; tests/test_cross_language.py does the reverse with the
Swift-encoded fixtures. Keep the canonical values in sync with
StreamCoreTests/CrossLanguageTests.swift.
"""

from pathlib import Path

from iphone_rerun.v1 import common_pb2, control_pb2, video_pb2

FIXTURE_DIR: Path = Path(__file__).parent / "v1"

UINT64_MAX: int = 2**64 - 1
INT64_MAX: int = 2**63 - 1


def canonical_video_sample() -> video_pb2.VideoSample:
    """Build the shared canonical VideoSample.

    Returns:
        Fully populated sample covering integer-width and unicode edges.
    """
    return video_pb2.VideoSample(
        identity=common_pb2.SampleIdentity(
            node_id="node-α",
            stream_id="video/ultrawide",
            session_id="sess-0123456789abcdef",
            stream_epoch=3,
            sequence=UINT64_MAX,
            capture_id=42,
            source_timestamp_ns=-123_456_789,
            clock_domain_id="mach_absolute",
        ),
        keyframe=True,
        codec_config_id=7,
        send_timestamp_ns=INT64_MAX,
        payload=bytes([0x00, 0x00, 0x00, 0x01, 0x65, 0xFF]),
    )


def canonical_node_hello() -> control_pb2.NodeMessage:
    """Build the shared canonical NodeMessage hello.

    Returns:
        Hello wrapped in the control oneof.
    """
    return control_pb2.NodeMessage(
        hello=control_pb2.NodeHello(
            protocol_version=control_pb2.PROTOCOL_VERSION_1,
            node_id="node-α",
            model="iPhone13,1",
            camera="rear-ultra-wide",
        )
    )


def main() -> None:
    """Serialize both canonical messages into committed fixtures."""
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    (FIXTURE_DIR / "video_sample.python.binpb").write_bytes(
        canonical_video_sample().SerializeToString()
    )
    (FIXTURE_DIR / "node_hello.python.binpb").write_bytes(
        canonical_node_hello().SerializeToString()
    )
    print(f"wrote fixtures to {FIXTURE_DIR}")


if __name__ == "__main__":
    main()
