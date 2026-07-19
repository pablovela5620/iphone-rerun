"""Video luma decoding and sub-frame flash-onset detection."""

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from statistics import median
from typing import Final

import av
import numpy as np

from iphone_rerun.samples import VideoSampleEvent


BRIGHT_REFERENCE_PERCENTILE: Final[float] = 99.0
MIN_FLASH_CONTRAST_LUMA: Final[float] = 15.0


@dataclass(frozen=True, slots=True)
class LumaFrame:
    """One decoded video frame reduced to exposure timing and mean luma."""

    midpoint_ns: int
    """Frame exposure midpoint in the node clock domain."""
    mean_luma: float
    """Mean frame luminance on an arbitrary linear scale."""


@dataclass(frozen=True, slots=True)
class FlashOnset:
    """Sub-frame estimate of one dark-to-bright flash transition."""

    time_ns: int
    """Estimated flash onset in the frame's clock domain."""
    frame_midpoint_ns: int
    """Timestamp of the partially exposed onset frame."""
    luma_fraction: float
    """Onset-frame luma normalized between measured dark and bright levels."""
    uncertainty_ns: int
    """Timing uncertainty from the unobserved exposure interval."""


def detect_flash_onsets(
    frames: Sequence[LumaFrame],
    *,
    threshold_fraction: float = 0.5,
) -> list[FlashOnset]:
    """Detect dark-to-bright crossings and refine them within each exposure.

    The point estimate treats the decoded PTS as the exposure midpoint and
    the frame period as the exposure duration: a normalized luma fraction of
    one places onset at the leading edge, and zero at the trailing edge.
    Neither assumption is proven by today's MCAP payload, so every onset
    carries half a frame period of uncertainty. AVFoundation exposure start
    and duration metadata would replace both assumptions when recorded.

    Args:
        frames: Time-ordered frame midpoints and mean luminance values.
        threshold_fraction: Normalized dark-to-bright crossing threshold.

    Returns:
        Detected onsets in the same clock domain as ``midpoint_ns``.

    Raises:
        ValueError: If the threshold is invalid or the frames have no usable flash contrast.
    """
    if not 0.0 < threshold_fraction < 1.0:
        raise ValueError("threshold_fraction must be between zero and one")
    if len(frames) < 2:
        return []
    luma_values: list[float] = [frame.mean_luma for frame in frames]
    dark_luma: float = median(luma_values)
    bright_luma: float = float(
        np.percentile(luma_values, BRIGHT_REFERENCE_PERCENTILE, method="nearest")
    )
    luma_range: float = bright_luma - dark_luma
    if luma_range < MIN_FLASH_CONTRAST_LUMA:
        raise ValueError(
            f"no usable flash contrast: {luma_range:.1f} luma units "
            f"(minimum {MIN_FLASH_CONTRAST_LUMA:.1f})"
        )
    frame_intervals_ns: list[int] = [
        right.midpoint_ns - left.midpoint_ns
        for left, right in zip(frames, frames[1:])
        if right.midpoint_ns > left.midpoint_ns
    ]
    if not frame_intervals_ns:
        return []
    frame_period_ns: int = round(median(frame_intervals_ns))
    fractions: list[float] = [
        min(1.0, max(0.0, (frame.mean_luma - dark_luma) / luma_range))
        for frame in frames
    ]
    onsets: list[FlashOnset] = []
    ready_for_onset: bool = fractions[0] < threshold_fraction
    frame_index: int
    for frame_index in range(1, len(frames)):
        fraction: float = fractions[frame_index]
        if fraction < threshold_fraction:
            ready_for_onset = True
            continue
        if not ready_for_onset:
            continue
        ready_for_onset = False
        frame: LumaFrame = frames[frame_index]
        relative_to_midpoint_ns: int = round((0.5 - fraction) * frame_period_ns)
        onsets.append(
            FlashOnset(
                time_ns=frame.midpoint_ns + relative_to_midpoint_ns,
                frame_midpoint_ns=frame.midpoint_ns,
                luma_fraction=fraction,
                uncertainty_ns=frame_period_ns // 2,
            )
        )
    return onsets


def decode_luma_frames(events: Sequence[VideoSampleEvent]) -> list[LumaFrame]:
    """Decode Annex-B video access units and calculate mean luma per frame.

    Args:
        events: Time-ordered video events from one node and logical stream.

    Returns:
        Decoded frame midpoints in node time with mean grayscale luma.
    """
    ordered_events: list[VideoSampleEvent] = sorted(
        events,
        key=lambda event: (
            event.stream_epoch,
            event.source_timestamp_ns,
            event.sequence,
        ),
    )
    luma_frames: list[LumaFrame] = []
    decoder: av.CodecContext | None = None
    decoder_key: tuple[int, int] | None = None

    def append_frames(decoded_frames: Sequence[av.VideoFrame]) -> None:
        """Reduce decoded gray frames while preserving packet timestamps."""
        decoded_frame: av.VideoFrame
        for decoded_frame in decoded_frames:
            if decoded_frame.pts is None or decoded_frame.time_base is None:
                continue
            midpoint_ns: int = round(
                decoded_frame.pts * decoded_frame.time_base * 1_000_000_000
            )
            gray_hw: np.ndarray = decoded_frame.to_ndarray(format="gray")
            mean_luma: float = float(np.mean(gray_hw, dtype=np.float64))
            luma_frames.append(
                LumaFrame(midpoint_ns=midpoint_ns, mean_luma=mean_luma)
            )

    def flush_decoder(active_decoder: av.CodecContext) -> None:
        """Flush delayed frames while tolerating a truncated final access unit."""
        try:
            append_frames(active_decoder.decode(None))
        except av.error.InvalidDataError:
            pass

    event: VideoSampleEvent
    for event in ordered_events:
        event_decoder_key: tuple[int, int] = (event.stream_epoch, event.codec_config_id)
        if decoder is None or event_decoder_key != decoder_key:
            if decoder is not None:
                flush_decoder(decoder)
            decoder = av.CodecContext.create("h264", "r")
            decoder_key = event_decoder_key
        packet: av.Packet = av.Packet(event.payload)
        packet.pts = event.source_timestamp_ns
        packet.dts = event.source_timestamp_ns
        packet.time_base = Fraction(1, 1_000_000_000)
        try:
            append_frames(decoder.decode(packet))
        except av.error.InvalidDataError:
            continue
    if decoder is not None:
        flush_decoder(decoder)
    return sorted(luma_frames, key=lambda frame: frame.midpoint_ns)
