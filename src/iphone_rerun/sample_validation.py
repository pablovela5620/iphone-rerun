"""Pure validation helpers for streamed sensor samples."""

import math
from io import BytesIO
from PIL import Image

from iphone_rerun.streams import POSE_ARKIT, POSE_MOTION
from iphone_rerun.v1 import calibration_pb2, depth_pb2, pose_pb2


def validate_image_layout(
    width: int,
    height: int,
    row_stride: int,
    bytes_per_pixel: int,
    data: bytes,
) -> bool:
    """Return whether an image payload has valid dimensions, stride, and size."""
    return (
        width > 0
        and height > 0
        and row_stride >= width * bytes_per_pixel
        and len(data) == row_stride * height
    )


def validate_depth_sample(sample: depth_pb2.DepthSample) -> str | None:
    """Return the rejection reason for an invalid depth sample, if any."""
    if sample.encoding == depth_pb2.DEPTH_ENCODING_PNG_UINT16_MILLIMETERS:
        if (not 0 < sample.width <= 8192 or not 0 < sample.height <= 8192
            or sample.width * sample.height > 16_777_216
            or sample.row_stride_bytes != sample.width * 2
            or not math.isfinite(sample.unit_scale)
            or abs(sample.unit_scale - 0.001) > 1e-9 or sample.invalid_value != 0
            or len(sample.data) < 33 or sample.data[:8] != b"\x89PNG\r\n\x1a\n"
            or sample.data[12:16] != b"IHDR" or sample.data[24:26] != b"\x10\x00"):
            return "invalid PNG depth image"
        try:
            with Image.open(BytesIO(sample.data)) as image:
                if image.size != (sample.width, sample.height):
                    return "PNG depth dimensions mismatch"
                image.verify()
        except (OSError, ValueError, SyntaxError):
            return "invalid PNG depth image"
        return None
    if (
        sample.encoding != depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE
        or not validate_image_layout(
            sample.width,
            sample.height,
            sample.row_stride_bytes,
            2,
            sample.data,
        )
        or abs(sample.unit_scale - 0.001) > 1e-9
        or sample.invalid_value != 0
    ):
        return "invalid V4 depth image"
    return None


def validate_pose_sample(sample: pose_pb2.PoseSample) -> str | None:
    """Return the rejection reason for an invalid explicitly typed pose."""
    pose_variant: str | None = sample.WhichOneof("pose")
    if pose_variant is None:
        return "pose sample must set world or attitude"
    if sample.identity.stream_id == POSE_MOTION:
        if pose_variant != "attitude":
            return "pose/motion requires device attitude"
        attitude: pose_pb2.DeviceAttitude = sample.attitude
        quaternion_xyzw: tuple[float, float, float, float] = (
            attitude.quaternion_x,
            attitude.quaternion_y,
            attitude.quaternion_z,
            attitude.quaternion_w,
        )
    elif sample.identity.stream_id == POSE_ARKIT:
        if pose_variant != "world":
            return "pose/arkit requires world pose"
        world: pose_pb2.WorldPose = sample.world
        quaternion_xyzw = (
            world.quaternion_x,
            world.quaternion_y,
            world.quaternion_z,
            world.quaternion_w,
        )
    else:
        return None
    if not all(math.isfinite(value) for value in quaternion_xyzw) or sum(
        value * value for value in quaternion_xyzw
    ) == 0.0:
        return "pose quaternion must be finite and nonzero"
    if pose_variant == "world":
        if not world.HasField("intrinsics"):
            return "ARKit pose requires intrinsics"
        intrinsics: pose_pb2.CameraIntrinsics = world.intrinsics
        values: tuple[float, float, float, float] = (
            intrinsics.fx,
            intrinsics.fy,
            intrinsics.cx,
            intrinsics.cy,
        )
        if (
            not all(math.isfinite(value) for value in values)
            or intrinsics.fx <= 0.0
            or intrinsics.fy <= 0.0
            or intrinsics.width == 0
            or intrinsics.height == 0
        ):
            return "ARKit pose intrinsics and resolution must be valid"
    return None


def validate_camera_calibration(
    camera: calibration_pb2.CameraCalibration,
) -> str | None:
    """Return the rejection reason for an invalid camera calibration."""
    if camera.HasField("parent_from_camera") and len(camera.parent_from_camera.values) != 16:
        return (
            f"calibration {camera.stream_id} parent_from_camera must contain "
            "exactly 16 values"
        )
    return None
