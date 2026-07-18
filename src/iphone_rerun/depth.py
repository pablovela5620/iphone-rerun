"""Protocol V3 depth conversion and wire-layout helpers."""

import numpy as np


def encode_depth_meters(
    depth_hw: np.ndarray,
    row_stride_bytes: int | None = None,
) -> bytes:
    """Convert a float32 meters image to packed little-endian uint16 millimeters.

    Arithmetic is Float32 and ties round to the nearest even millimeter,
    matching Swift. Zero, negative, non-finite, and overflowing rounded values
    encode as the protocol invalid value zero.

    Args:
        depth_hw: Float depth image in meters with shape ``(height, width)``.
        row_stride_bytes: Output bytes per row, or tightly packed when None.

    Returns:
        Row-major little-endian uint16 depth bytes, including zero padding.

    Raises:
        ValueError: If dimensions or row stride cannot describe the image.
    """
    if depth_hw.ndim != 2 or depth_hw.shape[0] <= 0 or depth_hw.shape[1] <= 0:
        raise ValueError("depth image must have positive height and width")
    height: int = int(depth_hw.shape[0])
    width: int = int(depth_hw.shape[1])
    packed_stride: int = width * 2
    stride: int = packed_stride if row_stride_bytes is None else row_stride_bytes
    if stride < packed_stride:
        raise ValueError("row stride must hold every uint16 pixel")

    meters_hw: np.ndarray = np.asarray(depth_hw, dtype=np.float32)
    valid_hw: np.ndarray = (
        np.isfinite(meters_hw) & (meters_hw > 0.0) & (meters_hw < 65.536)
    )
    millimeters_hw: np.ndarray = np.zeros((height, width), dtype="<u2")
    rounded_hw: np.ndarray = np.rint(
        meters_hw[valid_hw] * np.float32(1000.0)
    )
    millimeters_hw[valid_hw] = rounded_hw.astype("<u2")
    if stride == packed_stride:
        return millimeters_hw.tobytes(order="C")

    encoded: bytearray = bytearray(height * stride)
    row_index: int
    for row_index in range(height):
        start: int = row_index * stride
        encoded[start : start + packed_stride] = millimeters_hw[row_index].tobytes()
    return bytes(encoded)
