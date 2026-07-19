"""Synthetic H.264 video generation for local ingest testing."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from itertools import chain
from typing import TypeAlias

import av
import numpy as np
from jaxtyping import UInt8
from numpy import ndarray

VideoFrameArray: TypeAlias = UInt8[ndarray, "height width"] | UInt8[
    ndarray, "height width rgb=3"
]


@dataclass(slots=True, frozen=True)
class SyntheticSample:
    """One encoded synthetic H.264 access unit."""

    pts_ns: int
    """Presentation timestamp in nanoseconds."""
    keyframe: bool
    """Whether the access unit is independently decodable."""
    data: bytes
    """Annex-B encoded H.264 access-unit bytes."""


def annex_b_nal_types(data: bytes) -> list[int]:
    """Return H.264 NAL unit types from Annex-B access-unit bytes.

    Args:
        data: Encoded Annex-B access-unit bytes.

    Returns:
        NAL unit type values in stream order.
    """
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


def _render_frame(width: int, height: int, frame_index: int) -> np.ndarray:
    """Render one vivid moving RGB test frame.

    Args:
        width: Frame width in pixels.
        height: Frame height in pixels.
        frame_index: Zero-based animation frame number.

    Returns:
        RGB uint8 image with shape ``(height, width, 3)``.
    """
    x_w: np.ndarray = np.arange(width, dtype=np.uint16)[None, :]
    y_h: np.ndarray = np.arange(height, dtype=np.uint16)[:, None]
    rgb_hwc: np.ndarray = np.empty((height, width, 3), dtype=np.uint8)
    rgb_hwc[..., 0] = (x_w + frame_index * 7) % 256
    rgb_hwc[..., 1] = (y_h * 2 + frame_index * 11) % 256
    rgb_hwc[..., 2] = ((x_w // 2) + (y_h // 2) + frame_index * 17) % 256

    square_size: int = max(12, min(width, height) // 5)
    travel_x: int = max(1, width - square_size)
    travel_y: int = max(1, height - square_size)
    square_x: int = (frame_index * 13) % (2 * travel_x)
    square_y: int = (frame_index * 9) % (2 * travel_y)
    square_x = min(square_x, 2 * travel_x - square_x)
    square_y = min(square_y, 2 * travel_y - square_y)
    rgb_hwc[square_y : square_y + square_size, square_x : square_x + square_size] = (
        255,
        255,
        32,
    )

    stripe_height: int = min(16, height)
    stripe_width: int = max(1, width // 16)
    bit_index: int
    for bit_index in range(16):
        stripe_start: int = bit_index * stripe_width
        stripe_end: int = min(width, stripe_start + stripe_width)
        stripe_value: int = 255 if frame_index & (1 << bit_index) else 0
        rgb_hwc[:stripe_height, stripe_start:stripe_end] = (
            stripe_value,
            32,
            255 - stripe_value,
        )
    return rgb_hwc


def generate_synthetic_depth(width: int, height: int, frame_index: int) -> np.ndarray:
    """Generate a deterministic animated radial depth image in meters.

    Args:
        width: Image width in pixels.
        height: Image height in pixels.
        frame_index: Zero-based animation frame number.

    Returns:
        Float32 meters image with shape ``(height, width)``.

    Raises:
        ValueError: If either image dimension is non-positive.
    """
    if width <= 0 or height <= 0:
        raise ValueError("depth dimensions must be positive")
    x_w: np.ndarray = np.linspace(-1.0, 1.0, width, dtype=np.float32)[None, :]
    y_h: np.ndarray = np.linspace(-1.0, 1.0, height, dtype=np.float32)[:, None]
    phase: float = frame_index * 0.05
    depth_hw: np.ndarray = 0.5 + np.sqrt(x_w * x_w + y_h * y_h) + phase
    return depth_hw.astype(np.float32)


def generate_h264_samples(
    width: int = 1280,
    height: int = 720,
    fps: int = 30,
    duration_seconds: float = 4.0,
) -> list[SyntheticSample]:
    """Generate a vivid synthetic Annex-B H.264 sequence.

    Args:
        width: Encoded frame width in pixels.
        height: Encoded frame height in pixels.
        fps: Frames per second and encoder time-base denominator.
        duration_seconds: Approximate generated duration in seconds.

    Returns:
        Encoded access units in presentation order.

    Raises:
        ValueError: If dimensions, frame rate, or duration are not positive.
    """
    if width <= 0 or height <= 0 or fps <= 0 or duration_seconds <= 0.0:
        raise ValueError("width, height, fps, and duration_seconds must be positive")

    frame_count: int = round(fps * duration_seconds)
    frames_rgb: Iterator[VideoFrameArray] = (
        _render_frame(width, height, frame_index) for frame_index in range(frame_count)
    )
    return generate_h264_samples_from_frames(frames_rgb, fps=fps)


def generate_h264_samples_from_frames(
    frames: Iterable[VideoFrameArray],
    *,
    fps: int = 30,
    keyframe_interval: int = 30,
) -> list[SyntheticSample]:
    """Encode supplied grayscale or RGB frames as timed Annex-B H.264.

    Args:
        frames: Grayscale uint8 ``(height, width)`` or RGB uint8
            ``(height, width, 3)`` frames with one common even resolution.
        fps: Frames per second and encoder time-base denominator.
        keyframe_interval: Maximum frames between self-describing keyframes;
            use one for an all-intra stream.

    Returns:
        Encoded access units in presentation order.

    Raises:
        ValueError: If the frame sequence or encoding configuration is invalid.
    """
    if fps <= 0 or keyframe_interval <= 0:
        raise ValueError("fps and keyframe_interval must be positive")
    frame_iterator: Iterator[VideoFrameArray] = iter(frames)
    try:
        first_frame: VideoFrameArray = next(frame_iterator)
    except StopIteration as error:
        raise ValueError("at least one frame is required") from error
    first_frame_array: VideoFrameArray = _validated_video_frame(first_frame)
    height: int = first_frame_array.shape[0]
    width: int = first_frame_array.shape[1]
    if width % 2 or height % 2:
        raise ValueError("H.264 yuv420p frame dimensions must be even")

    time_base: Fraction = Fraction(1, fps)
    codec: av.CodecContext = av.CodecContext.create("libx264", "w")
    codec.width = width
    codec.height = height
    codec.pix_fmt = "yuv420p"
    codec.time_base = time_base
    codec.framerate = Fraction(fps, 1)
    codec.options = {
        "g": str(keyframe_interval),
        "keyint_min": str(keyframe_interval),
        "preset": "veryfast",
        "tune": "zerolatency",
        "repeat_headers": "1",
        "x264-params": f"repeat-headers=1:scenecut=0:keyint={keyframe_interval}",
    }
    codec.open()

    samples: list[SyntheticSample] = []

    def append_packets(packets: list[av.Packet]) -> None:
        """Append encoded packets as public synthetic samples.

        Args:
            packets: Packets returned by the encoder.
        """
        packet: av.Packet
        for packet in packets:
            if packet.pts is None or packet.time_base is None:
                raise RuntimeError("H.264 encoder returned a packet without timing")
            pts_seconds: Fraction = packet.pts * packet.time_base
            pts_ns: int = round(float(pts_seconds) * 1_000_000_000)
            data: bytes = bytes(packet)
            samples.append(
                SyntheticSample(
                    pts_ns=pts_ns,
                    keyframe=packet.is_keyframe,
                    data=data,
                )
            )

    frame_index: int = 0
    frame_array: VideoFrameArray
    for frame_array in chain((first_frame_array,), frame_iterator):
        validated_frame_array: VideoFrameArray = _validated_video_frame(frame_array)
        if validated_frame_array.shape[:2] != (height, width):
            raise ValueError("all supplied frames must have one common resolution")
        frame_format: str = "gray" if validated_frame_array.ndim == 2 else "rgb24"
        rgb_frame: av.VideoFrame = av.VideoFrame.from_ndarray(
            validated_frame_array,
            format=frame_format,
        )
        yuv_frame: av.VideoFrame = rgb_frame.reformat(format="yuv420p")
        yuv_frame.pts = frame_index
        yuv_frame.time_base = time_base
        encoded_packets: list[av.Packet] = codec.encode(yuv_frame)
        append_packets(encoded_packets)
        frame_index += 1

    flushed_packets: list[av.Packet] = codec.encode(None)
    append_packets(flushed_packets)
    return samples


def _validated_video_frame(frame: VideoFrameArray) -> VideoFrameArray:
    """Return one contiguous uint8 grayscale or RGB encoder frame."""
    frame_array: VideoFrameArray = np.asarray(frame)
    if frame_array.dtype != np.uint8:
        raise ValueError("supplied frames must have dtype uint8")
    if frame_array.ndim == 2:
        pass
    elif frame_array.ndim != 3 or frame_array.shape[2] != 3:
        raise ValueError("supplied frames must be grayscale (H, W) or RGB (H, W, 3)")
    if frame_array.shape[0] <= 0 or frame_array.shape[1] <= 0:
        raise ValueError("supplied frame dimensions must be positive")
    return np.ascontiguousarray(frame_array)
