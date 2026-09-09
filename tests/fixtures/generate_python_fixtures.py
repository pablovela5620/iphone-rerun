"""Write the Python-encoded cross-language protobuf fixtures.

Run from the repo root after any proto change:

    pixi run python tests/fixtures/generate_python_fixtures.py

The Swift test suite decodes these bytes and asserts the canonical values in
CANONICAL_* below; tests/test_cross_language.py does the reverse with the
Swift-encoded fixtures. Keep the canonical values in sync with
StreamCoreTests/CrossLanguageTests.swift.
"""

from pathlib import Path

from iphone_rerun.streams import (
    DEPTH_ARKIT,
    IMU_MOTION,
    POSE_ARKIT,
    POSE_MOTION,
    VIDEO_ULTRAWIDE,
    VIDEO_WIDE,
)
from iphone_rerun.v1 import (
    calibration_pb2,
    capability_pb2,
    common_pb2,
    control_pb2,
    depth_pb2,
    imu_pb2,
    pose_pb2,
    video_pb2,
)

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
            stream_id=VIDEO_ULTRAWIDE,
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
            protocol_version=control_pb2.PROTOCOL_VERSION_7,
            node_id="node-α",
            model="iPhone13,1",
            camera="rear-ultra-wide",
            capabilities=capability_pb2.NodeCapabilities(
                streams=[
                    capability_pb2.StreamCapability(
                        stream_id=IMU_MOTION,
                        supported=True,
                        detail="accelerometer + gyroscope",
                    ),
                    capability_pb2.StreamCapability(
                        stream_id=DEPTH_ARKIT,
                        supported=False,
                        detail="no LiDAR/sceneDepth on this device",
                    ),
                ]
            ),
        )
    )


def canonical_pose_sample() -> pose_pb2.PoseSample:
    """Build the shared canonical PoseSample.

    Returns:
        Fully populated ARKit pose and native-resolution intrinsics sample.
    """
    half_sqrt_two: float = 2**-0.5
    return pose_pb2.PoseSample(
        identity=common_pb2.SampleIdentity(
            node_id="node-α",
            stream_id=POSE_ARKIT,
            session_id="sess-0123456789abcdef",
            stream_epoch=3,
            sequence=UINT64_MAX,
            capture_id=42,
            source_timestamp_ns=-123_456_789,
            clock_domain_id="mach_absolute",
        ),
        world=pose_pb2.WorldPose(
            translation_x=1.0,
            translation_y=2.0,
            translation_z=3.0,
            quaternion_x=0.0,
            quaternion_y=half_sqrt_two,
            quaternion_z=0.0,
            quaternion_w=half_sqrt_two,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=1500.0,
                fy=1500.0,
                cx=960.0,
                cy=540.0,
                width=1920,
                height=1080,
            ),
        ),
    )


def canonical_imu_sample() -> imu_pb2.ImuSample:
    """Build the shared canonical raw IMU sample."""
    return imu_pb2.ImuSample(
        identity=common_pb2.SampleIdentity(
            node_id="node-α", stream_id=IMU_MOTION,
            session_id="sess-0123456789abcdef", stream_epoch=3,
            sequence=UINT64_MAX, capture_id=43,
            source_timestamp_ns=-123_456_789, clock_domain_id="mach_absolute",
        ),
        accel_x=1.25, accel_y=-2.5, accel_z=9.75,
        gyro_x=0.125, gyro_y=-0.25, gyro_z=0.5,
    )


def canonical_attitude_sample() -> pose_pb2.PoseSample:
    """Build the shared canonical orientation-only attitude sample."""
    return pose_pb2.PoseSample(
        identity=common_pb2.SampleIdentity(
            node_id="node-α", stream_id=POSE_MOTION,
            session_id="sess-0123456789abcdef", stream_epoch=3,
            sequence=UINT64_MAX - 1, capture_id=43,
            source_timestamp_ns=-123_456_788, clock_domain_id="mach_absolute",
        ),
        attitude=pose_pb2.DeviceAttitude(
            quaternion_x=0.125,
            quaternion_y=-0.25,
            quaternion_z=0.5,
            quaternion_w=0.75,
        ),
    )


def canonical_calibration_report() -> calibration_pb2.CalibrationReport:
    """Build the shared canonical calibration with one present Mat4."""
    return calibration_pb2.CalibrationReport(
        node_id="node-α",
        session_id="sess-0123456789abcdef",
        stream_epoch=3,
        cameras=[calibration_pb2.CameraCalibration(
            stream_id=VIDEO_ULTRAWIDE,
            intrinsics=pose_pb2.CameraIntrinsics(
                fx=494.3, fy=494.0, cx=640.0, cy=360.0,
                width=1280, height=720,
            ),
            parent_stream_id=VIDEO_WIDE,
            parent_from_camera=calibration_pb2.Mat4(values=[
                1.0, 0.0, 0.0, 0.0,
                0.0, 1.0, 0.0, 0.0,
                0.0, 0.0, 1.0, 0.0,
                -0.014, 0.0, 0.0, 1.0,
            ]),
            calibration_id=7,
        )],
    )


def canonical_depth_sample() -> depth_pb2.DepthSample:
    """Build the shared canonical padded little-endian depth sample."""
    return depth_pb2.DepthSample(
        identity=common_pb2.SampleIdentity(
            node_id="node-α", stream_id=DEPTH_ARKIT,
            session_id="sess-0123456789abcdef", stream_epoch=3,
            sequence=UINT64_MAX, capture_id=42,
            source_timestamp_ns=-123_456_789, clock_domain_id="mach_absolute",
        ),
        width=2,
        height=2,
        row_stride_bytes=6,
        encoding=depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE,
        unit_scale=0.001,
        invalid_value=0,
        data=b"\xe8\x03\x00\x00\x00\x00\xff\xff\xd0\x07\x00\x00",
    )


def main() -> None:
    """Serialize all canonical messages into committed fixtures."""
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    (FIXTURE_DIR / "video_sample.python.binpb").write_bytes(
        canonical_video_sample().SerializeToString()
    )
    (FIXTURE_DIR / "node_hello.python.binpb").write_bytes(
        canonical_node_hello().SerializeToString()
    )
    (FIXTURE_DIR / "pose_sample.python.binpb").write_bytes(
        canonical_pose_sample().SerializeToString()
    )
    (FIXTURE_DIR / "attitude_sample.python.binpb").write_bytes(
        canonical_attitude_sample().SerializeToString()
    )
    (FIXTURE_DIR / "calibration_report.python.binpb").write_bytes(
        canonical_calibration_report().SerializeToString()
    )
    (FIXTURE_DIR / "imu_sample.python.binpb").write_bytes(
        canonical_imu_sample().SerializeToString()
    )
    (FIXTURE_DIR / "depth_sample.python.binpb").write_bytes(
        canonical_depth_sample().SerializeToString()
    )
    print(f"wrote fixtures to {FIXTURE_DIR}")


if __name__ == "__main__":
    main()
