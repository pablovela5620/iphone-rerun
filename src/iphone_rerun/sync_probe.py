"""Flash-onset analysis for multi-node capture synchronization evidence."""

import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from statistics import median
from typing import Any, Final, TypeAlias

import av
import numpy as np

from iphone_rerun.mcap_events import iter_segment_events, sorted_segment_paths
from iphone_rerun.samples import VideoSampleEvent
from iphone_rerun.streams import VIDEO_ULTRAWIDE, VIDEO_WIDE
from iphone_rerun.sync_report import SyncHistoryEntry
from iphone_rerun.time_sync import TIME_SYNC_ASSUMED_DRIFT_PPM
from iphone_rerun.v1 import video_pb2

VIDEO_SCHEMA: Final[frozenset[str]] = frozenset((video_pb2.VideoSample.DESCRIPTOR.full_name,))
DEFAULT_THRESHOLD_NS: Final[int] = 33_000_000
DEFAULT_TARGET_NS: Final[int] = 10_000_000
BRIGHT_REFERENCE_PERCENTILE: Final[float] = 99.0
MIN_FLASH_CONTRAST_LUMA: Final[float] = 15.0
REFINED_ONSET_RESIDUAL_NS: Final[Fraction] = Fraction(1, 4)
"""Observed-frame-period fraction bounding the measured 5.8-9.1 ms refined error."""
IndexPair: TypeAlias = tuple[int, int]
Alignment: TypeAlias = tuple[IndexPair, ...]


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


@dataclass(frozen=True, slots=True)
class FlashComparison:
    """One monotonic flash match present across every analyzed node."""

    flash_index: int
    """One-based flash index in reference-node order."""
    onset_ns_by_node: dict[str, int]
    """Coordinator-mapped onset time for each node."""
    delta_ns: int
    """Difference between the latest and earliest mapped onset."""
    combined_uncertainty_ns: int
    """Mapping uncertainty plus refined residual or unrefined endpoint terms."""
    adjusted_delta_ns: int
    """Observed delta plus combined endpoint uncertainty."""


@dataclass(frozen=True, slots=True)
class _MappedTime:
    """One node timestamp projected into coordinator time."""

    coordinator_ns: int
    """Projected coordinator monotonic timestamp."""
    uncertainty_ns: int
    """Mapping uncertainty after temporal-gap widening."""
    onset_uncertainty_ns: int = 0
    """Half-frame fallback uncertainty for an unrefined onset."""
    luma_fraction: float | None = None
    """Valid sub-frame luma fraction, or None when refinement was unavailable."""


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Cross-node flash timing evidence and acceptance gates."""

    flashes: tuple[FlashComparison, ...]
    """Complete monotonic onset matches across all nodes."""
    mean_delta_ns: float
    """Mean per-flash cross-node delta."""
    max_delta_ns: int
    """Worst per-flash cross-node delta."""
    mean_adjusted_delta_ns: float
    """Mean cross-node delta including endpoint uncertainties."""
    max_adjusted_delta_ns: int
    """Worst cross-node delta including endpoint uncertainties."""
    threshold_ns: int
    """Maximum accepted cross-node delta."""
    target_ns: int
    """Desired cross-node timing target."""
    pairing_window_ns: int
    """Maximum distance allowed by monotonic flash alignment."""
    matched_counts_by_node: dict[str, int]
    """Monotonic pair count retained for each node."""
    unmatched_counts_by_node: dict[str, int]
    """Observed flashes not retained by monotonic pairing."""
    required_matches: int
    """Minimum complete comparisons required by the coverage gate."""
    coverage_passed: bool
    """Whether every node covers at least 80 percent of the largest sequence."""
    failure_reasons: tuple[str, ...]
    """Human-readable reasons for a failed acceptance verdict."""
    passed: bool
    """Whether timing and coverage both pass the acceptance gate."""
    target_met: bool
    """Whether at least one match exists and the maximum meets the target."""


@dataclass(frozen=True, slots=True)
class NodeProbeEvidence:
    """Decoded flash evidence for one capture node."""

    stream_id: str
    """Video stream chosen for flash analysis."""
    frame_count: int
    """Number of successfully decoded frames in the probe window."""
    onsets_ns: tuple[int, ...]
    """Detected flash onsets in the node clock domain."""
    onset_uncertainties_ns: tuple[int, ...]
    """Per-onset exposure-timing uncertainty before clock mapping."""
    offset_ns: int
    """Final additive offset retained as a mapping fallback."""
    uncertainty_ns: int
    """Final time-sync uncertainty retained as a mapping fallback."""


@dataclass(frozen=True, slots=True)
class CaptureProbeAnalysis:
    """Complete sync-probe result for one accepted capture."""

    capture_id: str
    """Coordinator-generated capture identifier."""
    session_id: str
    """Coordinator process session identifier."""
    nodes: dict[str, NodeProbeEvidence]
    """Per-node decoded frames, onsets, and mapping quality."""
    comparison: ProbeResult
    """Nearest-flash comparisons and aggregate gates."""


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


def compare_flash_onsets(
    onsets_by_node: dict[str, Sequence[int]],
    offsets_by_node: dict[str, int],
    *,
    histories_by_node: dict[str, Sequence[SyncHistoryEntry]] | None = None,
    uncertainties_by_node: dict[str, int] | None = None,
    onset_uncertainties_by_node: dict[str, Sequence[int]] | None = None,
    onset_luma_fractions_by_node: dict[str, Sequence[float | None]] | None = None,
    threshold_ns: int = DEFAULT_THRESHOLD_NS,
    target_ns: int = DEFAULT_TARGET_NS,
) -> ProbeResult:
    """Map node onsets and align flashes monotonically within half a period.

    Args:
        onsets_by_node: Node-clock flash onset times for each node.
        offsets_by_node: Additive node-to-coordinator clock offsets.
        histories_by_node: Affine mappings published during the capture.
        uncertainties_by_node: Final mapping uncertainty fallback for each node.
        onset_uncertainties_by_node: Exposure-timing uncertainty for each onset.
        onset_luma_fractions_by_node: Valid sub-frame fractions, or None per
            onset when refinement was unavailable.
        threshold_ns: Maximum passing cross-node delta.
        target_ns: Desired cross-node delta.

    Returns:
        Complete per-flash comparisons and aggregate gate values.

    Raises:
        ValueError: If fewer than two nodes are provided or an offset is absent.
    """
    node_ids: list[str] = sorted(onsets_by_node)
    if len(node_ids) < 2:
        raise ValueError("sync probe requires at least two nodes")
    missing_offsets: list[str] = [
        node_id for node_id in node_ids if node_id not in offsets_by_node
    ]
    if missing_offsets:
        raise ValueError(f"missing sync offsets for: {', '.join(missing_offsets)}")
    histories: dict[str, Sequence[SyncHistoryEntry]] = histories_by_node or {}
    fallback_uncertainties: dict[str, int] = uncertainties_by_node or {}
    onset_uncertainties: dict[str, Sequence[int]] = onset_uncertainties_by_node or {}
    onset_luma_fractions: dict[str, Sequence[float | None]] = (
        onset_luma_fractions_by_node or {}
    )
    mapped_times_by_node: dict[str, list[_MappedTime]] = {}
    for node_id in node_ids:
        node_onset_uncertainties: Sequence[int] = onset_uncertainties.get(
            node_id,
            [0] * len(onsets_by_node[node_id]),
        )
        if len(node_onset_uncertainties) != len(onsets_by_node[node_id]):
            raise ValueError(f"onset uncertainty count does not match {node_id}")
        node_luma_fractions: Sequence[float | None] = onset_luma_fractions.get(
            node_id,
            [None] * len(onsets_by_node[node_id]),
        )
        if len(node_luma_fractions) != len(onsets_by_node[node_id]):
            raise ValueError(f"onset luma fraction count does not match {node_id}")
        mapped_times: list[_MappedTime] = []
        onset_ns: int
        onset_uncertainty_ns: int
        luma_fraction: float | None
        for onset_ns, onset_uncertainty_ns, luma_fraction in zip(
            onsets_by_node[node_id],
            node_onset_uncertainties,
            node_luma_fractions,
            strict=True,
        ):
            mapped: _MappedTime = _map_node_time(
                onset_ns,
                fallback_offset_ns=offsets_by_node[node_id],
                fallback_uncertainty_ns=fallback_uncertainties.get(node_id, 0),
                history=histories.get(node_id, ()),
            )
            mapped_times.append(
                _MappedTime(
                    coordinator_ns=mapped.coordinator_ns,
                    uncertainty_ns=mapped.uncertainty_ns,
                    onset_uncertainty_ns=onset_uncertainty_ns,
                    luma_fraction=luma_fraction,
                )
            )
        mapped_times_by_node[node_id] = sorted(
            mapped_times,
            key=lambda mapped: mapped.coordinator_ns,
        )
    mapped_by_node: dict[str, list[int]] = {
        node_id: [mapped.coordinator_ns for mapped in mapped_times]
        for node_id, mapped_times in mapped_times_by_node.items()
    }
    uncertainty_by_node_index: dict[str, list[int]] = {
        node_id: [mapped.uncertainty_ns for mapped in mapped_times]
        for node_id, mapped_times in mapped_times_by_node.items()
    }
    onset_uncertainty_by_node_index: dict[str, list[int]] = {
        node_id: [mapped.onset_uncertainty_ns for mapped in mapped_times]
        for node_id, mapped_times in mapped_times_by_node.items()
    }
    luma_fraction_by_node_index: dict[str, list[float | None]] = {
        node_id: [mapped.luma_fraction for mapped in mapped_times]
        for node_id, mapped_times in mapped_times_by_node.items()
    }
    cadence_intervals_ns: list[int] = [
        right_ns - left_ns
        for onsets_ns in mapped_by_node.values()
        for left_ns, right_ns in zip(onsets_ns, onsets_ns[1:])
        if right_ns > left_ns
    ]
    pairing_window_ns: int = (
        round(median(cadence_intervals_ns)) // 2
        if cadence_intervals_ns
        else threshold_ns
    )
    reference_node: str = min(
        node_ids,
        key=lambda node_id: (-len(mapped_by_node[node_id]), node_id),
    )
    aligned_by_node: dict[str, dict[int, int]] = {
        node_id: dict(
            _align_flash_sequences(
                mapped_by_node[reference_node],
                mapped_by_node[node_id],
                max_distance_ns=pairing_window_ns,
            )
        )
        for node_id in node_ids
        if node_id != reference_node
    }
    flashes: list[FlashComparison] = []
    reference_index: int
    reference_onset_ns: int
    for reference_index, reference_onset_ns in enumerate(mapped_by_node[reference_node]):
        onset_ns_by_node: dict[str, int] = {reference_node: reference_onset_ns}
        uncertainty_ns_by_node: dict[str, int] = {
            reference_node: uncertainty_by_node_index[reference_node][reference_index]
        }
        onset_uncertainty_ns_by_node: dict[str, int] = {
            reference_node: onset_uncertainty_by_node_index[reference_node][reference_index]
        }
        luma_fraction_by_node: dict[str, float | None] = {
            reference_node: luma_fraction_by_node_index[reference_node][reference_index]
        }
        for node_id in node_ids:
            if node_id == reference_node:
                continue
            selected_index: int | None = aligned_by_node[node_id].get(reference_index)
            if selected_index is None:
                break
            onset_ns_by_node[node_id] = mapped_by_node[node_id][selected_index]
            uncertainty_ns_by_node[node_id] = uncertainty_by_node_index[node_id][selected_index]
            onset_uncertainty_ns_by_node[node_id] = onset_uncertainty_by_node_index[node_id][selected_index]
            luma_fraction_by_node[node_id] = luma_fraction_by_node_index[node_id][selected_index]
        if len(onset_ns_by_node) != len(node_ids):
            continue
        onset_values_ns: list[int] = list(onset_ns_by_node.values())
        mapping_uncertainties_ns: list[int] = sorted(
            uncertainty_ns_by_node.values(),
            reverse=True,
        )
        mapping_uncertainty_ns: int = sum(mapping_uncertainties_ns[:2])
        if all(fraction is not None for fraction in luma_fraction_by_node.values()):
            frame_period_ns: int = max(onset_uncertainty_ns_by_node.values()) * 2
            onset_residual_ns: int = round(
                frame_period_ns * REFINED_ONSET_RESIDUAL_NS
            )
        else:
            unrefined_uncertainties_ns: list[int] = sorted(
                (
                    uncertainty_ns
                    for node_id, uncertainty_ns in onset_uncertainty_ns_by_node.items()
                    if luma_fraction_by_node[node_id] is None
                ),
                reverse=True,
            )
            onset_residual_ns = sum(unrefined_uncertainties_ns[:2])
        combined_uncertainty_ns: int = mapping_uncertainty_ns + onset_residual_ns
        delta_ns: int = max(onset_values_ns) - min(onset_values_ns)
        flashes.append(
            FlashComparison(
                flash_index=len(flashes) + 1,
                onset_ns_by_node=onset_ns_by_node,
                delta_ns=delta_ns,
                combined_uncertainty_ns=combined_uncertainty_ns,
                adjusted_delta_ns=delta_ns + combined_uncertainty_ns,
            )
        )
    deltas_ns: list[int] = [flash.delta_ns for flash in flashes]
    adjusted_deltas_ns: list[int] = [flash.adjusted_delta_ns for flash in flashes]
    mean_delta_ns: float = sum(deltas_ns) / len(deltas_ns) if deltas_ns else 0.0
    max_delta_ns: int = max(deltas_ns, default=0)
    mean_adjusted_delta_ns: float = (
        sum(adjusted_deltas_ns) / len(adjusted_deltas_ns)
        if adjusted_deltas_ns
        else 0.0
    )
    max_adjusted_delta_ns: int = max(adjusted_deltas_ns, default=0)
    has_evidence: bool = bool(flashes)
    max_flash_count: int = max(len(onsets_ns) for onsets_ns in mapped_by_node.values())
    required_matches: int = (4 * max_flash_count + 4) // 5
    pair_counts_by_node: dict[str, int] = {
        node_id: len(alignment)
        for node_id, alignment in aligned_by_node.items()
    }
    reference_match_count: int = min(
        pair_counts_by_node.values(),
        default=len(mapped_by_node[reference_node]),
    )
    matched_counts_by_node: dict[str, int] = {
        node_id: (
            reference_match_count
            if node_id == reference_node
            else pair_counts_by_node[node_id]
        )
        for node_id in node_ids
    }
    unmatched_counts_by_node: dict[str, int] = {
        node_id: len(mapped_by_node[node_id]) - matched_counts_by_node[node_id]
        for node_id in node_ids
    }
    coverage_passed: bool = (
        has_evidence
        and all(
            matched_count >= required_matches
            for matched_count in matched_counts_by_node.values()
        )
    )
    failure_reasons: list[str] = []
    if not coverage_passed:
        coverage_details: str = "; ".join(
            f"{node_id} matched {matched_counts_by_node[node_id]}/{max_flash_count}"
            for node_id in node_ids
        )
        failure_reasons.append(f"coverage below 80%: {coverage_details}")
    if has_evidence and max_adjusted_delta_ns > threshold_ns:
        failure_reasons.append(
            f"timing plus uncertainty {max_adjusted_delta_ns / 1_000_000.0:.2f} ms exceeds "
            f"{threshold_ns / 1_000_000.0:.2f} ms gate"
        )
    return ProbeResult(
        flashes=tuple(flashes),
        mean_delta_ns=mean_delta_ns,
        max_delta_ns=max_delta_ns,
        mean_adjusted_delta_ns=mean_adjusted_delta_ns,
        max_adjusted_delta_ns=max_adjusted_delta_ns,
        threshold_ns=threshold_ns,
        target_ns=target_ns,
        pairing_window_ns=pairing_window_ns,
        matched_counts_by_node=matched_counts_by_node,
        unmatched_counts_by_node=unmatched_counts_by_node,
        required_matches=required_matches,
        coverage_passed=coverage_passed,
        failure_reasons=tuple(failure_reasons),
        passed=coverage_passed and max_adjusted_delta_ns <= threshold_ns,
        target_met=coverage_passed and max_adjusted_delta_ns <= target_ns,
    )


def _align_flash_sequences(
    reference_ns: Sequence[int],
    candidate_ns: Sequence[int],
    *,
    max_distance_ns: int,
) -> Alignment:
    """Maximize monotonic matches, then minimize their total time distance."""
    empty: tuple[int, int, Alignment] = (0, 0, ())
    table: list[list[tuple[int, int, Alignment]]] = [
        [empty for _candidate in range(len(candidate_ns) + 1)]
        for _reference in range(len(reference_ns) + 1)
    ]
    reference_count: int
    candidate_count: int
    for reference_count in range(1, len(reference_ns) + 1):
        for candidate_count in range(1, len(candidate_ns) + 1):
            options: list[tuple[int, int, Alignment]] = [
                table[reference_count - 1][candidate_count],
                table[reference_count][candidate_count - 1],
            ]
            distance_ns: int = abs(
                reference_ns[reference_count - 1]
                - candidate_ns[candidate_count - 1]
            )
            if distance_ns <= max_distance_ns:
                previous: tuple[int, int, Alignment] = table[reference_count - 1][candidate_count - 1]
                options.append(
                    (
                        previous[0] + 1,
                        previous[1] + distance_ns,
                        previous[2] + ((reference_count - 1, candidate_count - 1),),
                    )
                )
            table[reference_count][candidate_count] = min(
                options,
                key=lambda option: (-option[0], option[1], option[2]),
            )
    return table[-1][-1][2]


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


def analyze_capture(
    accepted_root: Path,
    *,
    capture_id: str | None = None,
    stream_id: str | None = None,
    threshold_fraction: float = 0.5,
    start_seconds: float = 0.0,
    duration_seconds: float | None = None,
) -> CaptureProbeAnalysis:
    """Decode and compare flash timing from a capture's accepted tree.

    Args:
        accepted_root: Capture store's ``accepted`` directory.
        capture_id: Capture to select when the tree contains several reports.
        stream_id: Optional logical video stream override for every node.
        threshold_fraction: Normalized luma crossing threshold.
        start_seconds: Seconds after the earliest mapped frame to begin analysis.
        duration_seconds: Optional probe-window duration after ``start_seconds``.

    Returns:
        Per-node decoded evidence and cross-node timing gates.

    Raises:
        ValueError: If capture reports, sync mappings, nodes, or flashes are absent.
    """
    sync_payload: dict[str, Any]
    recording_directories: list[Path]
    sync_payload, recording_directories = _load_capture_sync_report(
        accepted_root,
        capture_id=capture_id,
    )
    sync_nodes_value: object = sync_payload.get("nodes")
    if not isinstance(sync_nodes_value, dict):
        raise ValueError("sync report has no node mappings")
    sync_nodes: dict[str, Any] = sync_nodes_value
    offsets_by_node: dict[str, int] = {}
    uncertainties_by_node: dict[str, int] = {}
    histories_by_node: dict[str, list[SyncHistoryEntry]] = {}
    for node_id, node_value in sync_nodes.items():
        if not isinstance(node_id, str) or not isinstance(node_value, dict):
            raise ValueError("sync report node entry is malformed")
        if not bool(node_value.get("synchronized", False)):
            raise ValueError(f"node {node_id} has only arrival-time anchoring")
        offsets_by_node[node_id] = int(node_value["offset_ns"])
        uncertainties_by_node[node_id] = int(node_value["uncertainty_ns"])
        history_value: object = node_value.get("history", [])
        if not isinstance(history_value, list):
            raise ValueError(f"node {node_id} has malformed sync history")
        history: list[SyncHistoryEntry] = []
        history_entry_value: object
        for history_entry_value in history_value:
            if not isinstance(history_entry_value, dict):
                raise ValueError(f"node {node_id} has malformed sync history")
            history_entry: dict[str, Any] = history_entry_value
            history.append(
                SyncHistoryEntry(
                    coordinator_ns=int(history_entry["coordinator_ns"]),
                    offset_ns=int(history_entry["offset_ns"]),
                    uncertainty_ns=int(history_entry["uncertainty_ns"]),
                    drift_ppm=float(history_entry["drift_ppm"]),
                )
            )
        histories_by_node[node_id] = history
    events_by_node_stream: dict[str, dict[str, list[VideoSampleEvent]]] = defaultdict(
        lambda: defaultdict(list)
    )
    recording_directory: Path
    for recording_directory in recording_directories:
        segment_path: Path
        for segment_path in sorted_segment_paths(recording_directory):
            event: object
            for event in iter_segment_events(segment_path, only=VIDEO_SCHEMA):
                if isinstance(event, VideoSampleEvent) and event.node_id in offsets_by_node:
                    events_by_node_stream[event.node_id][event.stream_id].append(event)
    selected_events_by_node: dict[str, tuple[str, list[VideoSampleEvent]]] = {}
    for node_id in sorted(offsets_by_node):
        streams: dict[str, list[VideoSampleEvent]] = events_by_node_stream.get(node_id, {})
        selected_stream_id: str = _select_stream(streams, stream_id)
        selected_events_by_node[node_id] = (selected_stream_id, streams[selected_stream_id])
    decoded_by_node: dict[str, list[LumaFrame]] = {
        node_id: decode_luma_frames(events)
        for node_id, (_selected_stream_id, events) in selected_events_by_node.items()
    }
    if any(not frames for frames in decoded_by_node.values()):
        empty_nodes: list[str] = [
            node_id for node_id, frames in decoded_by_node.items() if not frames
        ]
        raise ValueError(f"no decodable video frames for: {', '.join(empty_nodes)}")
    first_mapped_ns: int = min(
        _map_node_time_ns(
            frame.midpoint_ns,
            fallback_offset_ns=offsets_by_node[node_id],
            history=histories_by_node[node_id],
        )
        for node_id, frames in decoded_by_node.items()
        for frame in frames
    )
    window_start_ns: int = first_mapped_ns + round(start_seconds * 1_000_000_000.0)
    window_end_ns: int | None = (
        None
        if duration_seconds is None
        else window_start_ns + round(duration_seconds * 1_000_000_000.0)
    )
    nodes: dict[str, NodeProbeEvidence] = {}
    onsets_by_node: dict[str, list[int]] = {}
    onset_uncertainties_by_node: dict[str, list[int]] = {}
    onset_luma_fractions_by_node: dict[str, list[float | None]] = {}
    for node_id, frames in decoded_by_node.items():
        offset_ns: int = offsets_by_node[node_id]
        window_frames: list[LumaFrame] = [
            frame
            for frame in frames
            if _map_node_time_ns(
                frame.midpoint_ns,
                fallback_offset_ns=offset_ns,
                history=histories_by_node[node_id],
            )
            >= window_start_ns
            and (
                window_end_ns is None
                or _map_node_time_ns(
                    frame.midpoint_ns,
                    fallback_offset_ns=offset_ns,
                    history=histories_by_node[node_id],
                )
                <= window_end_ns
            )
        ]
        onsets: list[FlashOnset] = detect_flash_onsets(
            window_frames,
            threshold_fraction=threshold_fraction,
        )
        if not onsets:
            raise ValueError(f"no flash onsets detected for node {node_id}")
        selected_stream_id: str = selected_events_by_node[node_id][0]
        onsets_by_node[node_id] = [onset.time_ns for onset in onsets]
        onset_uncertainties_by_node[node_id] = [
            onset.uncertainty_ns for onset in onsets
        ]
        onset_luma_fractions_by_node[node_id] = [
            onset.luma_fraction for onset in onsets
        ]
        nodes[node_id] = NodeProbeEvidence(
            stream_id=selected_stream_id,
            frame_count=len(window_frames),
            onsets_ns=tuple(onsets_by_node[node_id]),
            onset_uncertainties_ns=tuple(onset_uncertainties_by_node[node_id]),
            offset_ns=offset_ns,
            uncertainty_ns=uncertainties_by_node[node_id],
        )
    comparison: ProbeResult = compare_flash_onsets(
        onsets_by_node,
        offsets_by_node,
        histories_by_node=histories_by_node,
        uncertainties_by_node=uncertainties_by_node,
        onset_uncertainties_by_node=onset_uncertainties_by_node,
        onset_luma_fractions_by_node=onset_luma_fractions_by_node,
    )
    return CaptureProbeAnalysis(
        capture_id=str(sync_payload["capture_id"]),
        session_id=str(sync_payload["session_id"]),
        nodes=nodes,
        comparison=comparison,
    )


def analysis_json(analysis: CaptureProbeAnalysis) -> dict[str, object]:
    """Convert a capture analysis into stable PR-evidence JSON."""
    comparison: ProbeResult = analysis.comparison
    return {
        "capture_id": analysis.capture_id,
        "session_id": analysis.session_id,
        "threshold_ms": comparison.threshold_ns / 1_000_000.0,
        "target_ms": comparison.target_ns / 1_000_000.0,
        "passed": comparison.passed,
        "target_met": comparison.target_met,
        "mean_delta_ms": comparison.mean_delta_ns / 1_000_000.0,
        "max_delta_ms": comparison.max_delta_ns / 1_000_000.0,
        "mean_adjusted_delta_ms": comparison.mean_adjusted_delta_ns / 1_000_000.0,
        "max_adjusted_delta_ms": comparison.max_adjusted_delta_ns / 1_000_000.0,
        "pairing_window_ms": comparison.pairing_window_ns / 1_000_000.0,
        "required_matches": comparison.required_matches,
        "coverage_passed": comparison.coverage_passed,
        "failure_reasons": list(comparison.failure_reasons),
        "nodes": {
            node_id: {
                "stream_id": node.stream_id,
                "frame_count": node.frame_count,
                "flash_count": len(node.onsets_ns),
                "matched_flash_count": comparison.matched_counts_by_node[node_id],
                "unmatched_flash_count": comparison.unmatched_counts_by_node[node_id],
                "offset_ms": node.offset_ns / 1_000_000.0,
                "mapping_uncertainty_ms": node.uncertainty_ns / 1_000_000.0,
                "exposure_timing_uncertainty_ms": [
                    uncertainty_ns / 1_000_000.0
                    for uncertainty_ns in node.onset_uncertainties_ns
                ],
            }
            for node_id, node in analysis.nodes.items()
        },
        "flashes": [
            {
                "flash": flash.flash_index,
                "onset_ms_by_node": {
                    node_id: onset_ns / 1_000_000.0
                    for node_id, onset_ns in flash.onset_ns_by_node.items()
                },
                "delta_ms": flash.delta_ns / 1_000_000.0,
                "combined_uncertainty_ms": flash.combined_uncertainty_ns / 1_000_000.0,
                "adjusted_delta_ms": flash.adjusted_delta_ns / 1_000_000.0,
            }
            for flash in comparison.flashes
        ],
    }


def write_analysis_json(path: Path, analysis: CaptureProbeAnalysis) -> None:
    """Write stable, human-readable sync-probe evidence JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(analysis_json(analysis), indent=2, sort_keys=True) + "\n")


def _load_capture_sync_report(
    accepted_root: Path,
    *,
    capture_id: str | None,
) -> tuple[dict[str, Any], list[Path]]:
    """Select one duplicated per-recording sync report from accepted data."""
    candidates: list[tuple[Path, dict[str, Any]]] = []
    sync_report_path: Path
    for sync_report_path in sorted(accepted_root.glob("*/sync_report.json")):
        payload_value: object = json.loads(sync_report_path.read_text())
        if not isinstance(payload_value, dict):
            raise ValueError(f"malformed sync report: {sync_report_path}")
        payload: dict[str, Any] = payload_value
        if capture_id is None or payload.get("capture_id") == capture_id:
            candidates.append((sync_report_path, payload))
    if not candidates:
        selection: str = "" if capture_id is None else f" for capture {capture_id}"
        raise ValueError(f"no sync reports found{selection} below {accepted_root}")
    capture_ids: set[str] = {str(payload.get("capture_id", "")) for _path, payload in candidates}
    if capture_id is None and len(capture_ids) != 1:
        raise ValueError("accepted tree contains several captures; pass --capture-id")
    selected_capture_id: str = capture_id or next(iter(capture_ids))
    selected: list[tuple[Path, dict[str, Any]]] = [
        (path, payload)
        for path, payload in candidates
        if payload.get("capture_id") == selected_capture_id
    ]
    reference_payload: dict[str, Any] = selected[0][1]
    reference_nodes: object = reference_payload.get("nodes")
    for path, payload in selected[1:]:
        if payload.get("session_id") != reference_payload.get("session_id") or payload.get("nodes") != reference_nodes:
            raise ValueError(f"inconsistent duplicated sync report: {path}")
    return reference_payload, [path.parent for path, _payload in selected]


def _map_node_time(
    node_time_ns: int,
    *,
    fallback_offset_ns: int,
    fallback_uncertainty_ns: int,
    history: Sequence[SyncHistoryEntry],
) -> _MappedTime:
    """Map one node timestamp with the affine estimate valid at that instant."""
    if not history:
        return _MappedTime(
            coordinator_ns=node_time_ns + fallback_offset_ns,
            uncertainty_ns=fallback_uncertainty_ns,
        )
    entries: list[SyncHistoryEntry] = sorted(
        history,
        key=lambda entry: entry.coordinator_ns,
    )

    def mapped_with(entry: SyncHistoryEntry) -> int:
        """Apply one mapping around its coordinator-domain anchor."""
        node_projected_ns: int = node_time_ns + entry.offset_ns
        drift_adjustment_ns: int = round(
            entry.drift_ppm
            * 1e-6
            * (node_projected_ns - entry.coordinator_ns)
        )
        return node_projected_ns + drift_adjustment_ns

    valid_entries: list[SyncHistoryEntry] = [
        entry
        for entry in entries
        if entry.coordinator_ns <= mapped_with(entry)
    ]
    selected: SyncHistoryEntry = valid_entries[-1] if valid_entries else entries[0]
    coordinator_ns: int = mapped_with(selected)
    gap_ns: int = abs(coordinator_ns - selected.coordinator_ns)
    widened_uncertainty_ns: int = selected.uncertainty_ns + round(
        gap_ns * TIME_SYNC_ASSUMED_DRIFT_PPM / 1_000_000.0
    )
    return _MappedTime(
        coordinator_ns=coordinator_ns,
        uncertainty_ns=widened_uncertainty_ns,
    )


def _map_node_time_ns(
    node_time_ns: int,
    *,
    fallback_offset_ns: int,
    history: Sequence[SyncHistoryEntry],
) -> int:
    """Map one node timestamp when only its projected time is needed."""
    mapped: _MappedTime = _map_node_time(
        node_time_ns,
        fallback_offset_ns=fallback_offset_ns,
        fallback_uncertainty_ns=0,
        history=history,
    )
    return mapped.coordinator_ns


def _select_stream(
    streams: dict[str, list[VideoSampleEvent]],
    requested_stream_id: str | None,
) -> str:
    """Choose the primary wide stream unless the operator overrides it."""
    if requested_stream_id is not None:
        if requested_stream_id not in streams:
            raise ValueError(f"requested stream {requested_stream_id!r} is unavailable")
        return requested_stream_id
    for preferred_stream_id in (VIDEO_WIDE, VIDEO_ULTRAWIDE):
        if preferred_stream_id in streams:
            return preferred_stream_id
    if not streams:
        raise ValueError("node has no accepted video stream")
    return min(streams, key=lambda candidate: (-len(streams[candidate]), candidate))
