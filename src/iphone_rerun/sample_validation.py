"""Pure validation helpers for streamed sensor samples."""

import math

from iphone_rerun.streams import POSE_ARKIT, POSE_MOTION
from iphone_rerun.v1 import depth_pb2, pose_pb2


def _validate_image_layout(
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


def _validate_depth_sample(sample: depth_pb2.DepthSample) -> str | None:
    """Return the rejection reason for an invalid depth sample, if any."""
    if (
        sample.encoding != depth_pb2.DEPTH_ENCODING_UINT16_MILLIMETERS_LE
        or not _validate_image_layout(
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


def _validate_pose_sample(sample: pose_pb2.PoseSample) -> str | None:
    """Return the rejection reason for an invalid stream-specific pose."""
    quaternion_xyzw: tuple[float, float, float, float] = (
        sample.pose.quaternion_x,
        sample.pose.quaternion_y,
        sample.pose.quaternion_z,
        sample.pose.quaternion_w,
    )
    if not all(math.isfinite(value) for value in quaternion_xyzw) or sum(
        value * value for value in quaternion_xyzw
    ) == 0.0:
        return "pose quaternion must be finite and nonzero"
    if sample.identity.stream_id == POSE_MOTION:
        translation_xyz: tuple[float, float, float] = (
            sample.pose.translation_x,
            sample.pose.translation_y,
            sample.pose.translation_z,
        )
        if any(value != 0.0 for value in translation_xyz):
            return "motion pose translation must be zero"
        if sample.HasField("intrinsics"):
            return "motion pose must not include intrinsics"
    elif sample.identity.stream_id == POSE_ARKIT:
        if not sample.HasField("intrinsics"):
            return "ARKit pose requires intrinsics"
        intrinsics: pose_pb2.CameraIntrinsics = sample.intrinsics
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
