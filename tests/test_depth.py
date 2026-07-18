"""Depth conversion and wire-layout tests for protocol V3."""

import struct

import numpy as np
import pytest

from iphone_rerun.depth import encode_depth_meters


def test_depth_meters_encode_uint16_millimeters_without_wrapping() -> None:
    """Finite positive depths round to mm; every invalid class becomes zero."""
    depth_hw: np.ndarray = np.array(
        [
            [0.0005, 0.0015, 0.0025, 1.2345],
            [65.5345, 65.535, 65.5355, 65.536],
            [0.0, -1.0, np.nan, np.inf],
        ],
        dtype=np.float32,
    )

    encoded: bytes = encode_depth_meters(depth_hw)

    assert struct.unpack("<12H", encoded) == (
        0,
        2,
        2,
        1234,
        65534,
        65535,
        0,
        0,
        0,
        0,
        0,
        0,
    )


def test_depth_encoding_is_little_endian_and_honors_row_stride() -> None:
    """Rows are little-endian uint16 with deterministic zero padding."""
    depth_hw: np.ndarray = np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32)

    encoded: bytes = encode_depth_meters(depth_hw, row_stride_bytes=6)

    assert encoded == b"\xe8\x03\xd0\x07\x00\x00\xb8\x0b\xa0\x0f\x00\x00"


@pytest.mark.parametrize(
    ("depth_hw", "row_stride_bytes"),
    [
        (np.zeros((2,), dtype=np.float32), None),
        (np.zeros((0, 2), dtype=np.float32), None),
        (np.zeros((2, 2), dtype=np.float32), 3),
    ],
)
def test_depth_encoding_rejects_invalid_dimensions_and_stride(
    depth_hw: np.ndarray,
    row_stride_bytes: int | None,
) -> None:
    """Wire buffers cannot be produced for malformed image layouts."""
    with pytest.raises(ValueError):
        encode_depth_meters(depth_hw, row_stride_bytes=row_stride_bytes)
