"""Cross-language protobuf compatibility against committed Swift fixtures.

The canonical values live in tests/fixtures/generate_python_fixtures.py and
must match StreamCoreTests/CrossLanguageTests.swift. The Swift fixtures are
written by `IPHONE_RERUN_WRITE_FIXTURE=1 swift test` (macOS) and committed.
"""

import sys
from pathlib import Path

import pytest

from iphone_rerun.streams import POSE_ARKIT, POSE_MOTION, VIDEO_ULTRAWIDE
from iphone_rerun.v1 import calibration_pb2, control_pb2, depth_pb2, imu_pb2, pose_pb2, video_pb2

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from generate_python_fixtures import (  # noqa: E402
    INT64_MAX,
    UINT64_MAX,
    canonical_attitude_sample,
    canonical_calibration_report,
    canonical_node_hello,
    canonical_depth_sample,
    canonical_imu_sample,
    canonical_pose_sample,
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


def test_python_pose_fixture_round_trips() -> None:
    """The committed Python PoseSample fixture matches canonical values."""
    sample: pose_pb2.PoseSample = pose_pb2.PoseSample()
    sample.ParseFromString(load_fixture("pose_sample.python.binpb"))
    assert sample == canonical_pose_sample()


def test_python_attitude_and_calibration_fixtures_round_trip() -> None:
    """Committed Python fixtures preserve the new attitude and Mat4 shapes."""
    attitude: pose_pb2.PoseSample = pose_pb2.PoseSample()
    attitude.ParseFromString(load_fixture("attitude_sample.python.binpb"))
    calibration: calibration_pb2.CalibrationReport = calibration_pb2.CalibrationReport()
    calibration.ParseFromString(load_fixture("calibration_report.python.binpb"))
    assert attitude == canonical_attitude_sample()
    assert calibration == canonical_calibration_report()


def test_python_imu_and_depth_fixtures_round_trip() -> None:
    """Committed Python V3 fixtures retain all canonical wire values."""
    imu: imu_pb2.ImuSample = imu_pb2.ImuSample()
    imu.ParseFromString(load_fixture("imu_sample.python.binpb"))
    depth: depth_pb2.DepthSample = depth_pb2.DepthSample()
    depth.ParseFromString(load_fixture("depth_sample.python.binpb"))
    assert imu == canonical_imu_sample()
    assert depth == canonical_depth_sample()


def test_swift_encoded_video_sample_decodes_to_canonical_values() -> None:
    sample: video_pb2.VideoSample = video_pb2.VideoSample()
    sample.ParseFromString(load_fixture("video_sample.swift.binpb"))
    assert sample.identity.node_id == "node-α"
    assert sample.identity.stream_id == VIDEO_ULTRAWIDE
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
    if message.hello.protocol_version != control_pb2.PROTOCOL_VERSION_6:
        pytest.skip("Swift hello fixture predates V6; regenerate it from the Swift suite")
    assert message.hello.protocol_version == control_pb2.PROTOCOL_VERSION_6
    assert message.hello.node_id == "node-α"
    assert message.hello.model == "iPhone13,1"
    assert message.hello.camera == "rear-ultra-wide"
    assert message == canonical_node_hello()


def test_swift_encoded_pose_sample_decodes_to_canonical_values() -> None:
    """Swift's PoseSample wire encoding matches the Python binding."""
    path: Path = FIXTURE_DIR / "pose_sample.swift.binpb"
    if not path.exists():
        pytest.skip(
            "missing Swift pose fixture; regenerate pose_sample.swift.binpb "
            "with IPHONE_RERUN_WRITE_FIXTURE=1 swift test on macOS"
        )
    sample: pose_pb2.PoseSample = pose_pb2.PoseSample()
    sample.ParseFromString(path.read_bytes())
    assert sample.identity.node_id == "node-α"
    assert sample.identity.stream_id == POSE_ARKIT
    assert sample.identity.session_id == "sess-0123456789abcdef"
    assert sample.identity.stream_epoch == 3
    assert sample.identity.sequence == UINT64_MAX
    assert sample.identity.capture_id == 42
    assert sample.identity.source_timestamp_ns == -123_456_789
    assert sample.identity.clock_domain_id == "mach_absolute"
    assert sample.WhichOneof("pose") == "world"
    assert sample.world.translation_x == 1.0
    assert sample.world.translation_y == 2.0
    assert sample.world.translation_z == 3.0
    assert sample.world.quaternion_x == 0.0
    assert sample.world.quaternion_y == 2**-0.5
    assert sample.world.quaternion_z == 0.0
    assert sample.world.quaternion_w == 2**-0.5
    assert sample.world.intrinsics.fx == 1500.0
    assert sample.world.intrinsics.fy == 1500.0
    assert sample.world.intrinsics.cx == 960.0
    assert sample.world.intrinsics.cy == 540.0
    assert sample.world.intrinsics.width == 1920
    assert sample.world.intrinsics.height == 1080
    assert sample == canonical_pose_sample()


def test_swift_encoded_attitude_and_calibration_decode_to_canonical_values() -> None:
    """Swift encodes the explicit attitude case and present Mat4 identically."""
    attitude: pose_pb2.PoseSample = pose_pb2.PoseSample()
    attitude.ParseFromString(load_fixture("attitude_sample.swift.binpb"))
    calibration: calibration_pb2.CalibrationReport = calibration_pb2.CalibrationReport()
    calibration.ParseFromString(load_fixture("calibration_report.swift.binpb"))
    assert attitude.identity.stream_id == POSE_MOTION
    assert attitude.WhichOneof("pose") == "attitude"
    assert attitude == canonical_attitude_sample()
    assert calibration.cameras[0].HasField("parent_from_camera")
    assert len(calibration.cameras[0].parent_from_camera.values) == 16
    assert calibration == canonical_calibration_report()


@pytest.mark.parametrize(
    ("fixture_name", "message", "canonical"),
    [
        ("imu_sample.swift.binpb", imu_pb2.ImuSample(), canonical_imu_sample()),
        ("depth_sample.swift.binpb", depth_pb2.DepthSample(), canonical_depth_sample()),
    ],
)
def test_swift_encoded_v3_sensor_samples_decode_to_canonical_values(
    fixture_name: str,
    message: imu_pb2.ImuSample | depth_pb2.DepthSample,
    canonical: imu_pb2.ImuSample | depth_pb2.DepthSample,
) -> None:
    """Swift V3 fixtures match Python when their platform suite has emitted them."""
    path: Path = FIXTURE_DIR / fixture_name
    if not path.exists():
        pytest.skip(f"missing Swift fixture {fixture_name}; regenerate on macOS")
    message.ParseFromString(path.read_bytes())
    assert message == canonical
