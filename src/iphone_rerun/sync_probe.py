"""Flash-onset analysis for multi-node capture synchronization evidence."""

import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from statistics import median
from typing import Any, Final

import av
import numpy as np

from iphone_rerun.mcap_events import iter_segment_events
from iphone_rerun.samples import VideoSampleEvent
from iphone_rerun.streams import VIDEO_ULTRAWIDE, VIDEO_WIDE
from iphone_rerun.v1 import video_pb2

VIDEO_SCHEMA: Final[frozenset[str]] = frozenset((video_pb2.VideoSample.DESCRIPTOR.full_name,))
DEFAULT_THRESHOLD_NS: Final[int] = 33_000_000
DEFAULT_TARGET_NS: Final[int] = 10_000_000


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


@dataclass(frozen=True, slots=True)
class FlashComparison:
    """One nearest-neighbor flash matched across every analyzed node."""

    flash_index: int
    """One-based flash index in reference-node order."""
    onset_ns_by_node: dict[str, int]
    """Coordinator-mapped onset time for each node."""
    delta_ns: int
    """Difference between the latest and earliest mapped onset."""


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Cross-node flash timing evidence and acceptance gates."""

    flashes: tuple[FlashComparison, ...]
    """Complete nearest-onset matches across all nodes."""
    mean_delta_ns: float
    """Mean per-flash cross-node delta."""
    max_delta_ns: int
    """Worst per-flash cross-node delta."""
    threshold_ns: int
    """Maximum accepted cross-node delta."""
    target_ns: int
    """Desired cross-node timing target."""
    passed: bool
    """Whether at least one match exists and the maximum passes the gate."""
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
    offset_ns: int
    """Additive offset used to map node time to coordinator time."""
    uncertainty_ns: int
    """Time-sync uncertainty reported for the capture."""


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

    A normalized luma fraction of one means the flash covered the entire
    exposure, placing its onset at the frame's leading edge. A fraction of
    zero places onset at the trailing edge.

    Args:
        frames: Time-ordered frame midpoints and mean luminance values.
        threshold_fraction: Normalized dark-to-bright crossing threshold.

    Returns:
        Detected onsets in the same clock domain as ``midpoint_ns``.

    Raises:
        ValueError: If the threshold is outside the open unit interval.
    """
    if not 0.0 < threshold_fraction < 1.0:
        raise ValueError("threshold_fraction must be between zero and one")
    if len(frames) < 2:
        return []
    dark_luma: float = min(frame.mean_luma for frame in frames)
    bright_luma: float = max(frame.mean_luma for frame in frames)
    luma_range: float = bright_luma - dark_luma
    if luma_range <= 0.0:
        return []
    frame_intervals_ns: list[int] = [
        right.midpoint_ns - left.midpoint_ns
        for left, right in zip(frames, frames[1:])
        if right.midpoint_ns > left.midpoint_ns
    ]
    if not frame_intervals_ns:
        return []
    exposure_ns: int = round(median(frame_intervals_ns))
    fractions: list[float] = [
        min(1.0, max(0.0, (frame.mean_luma - dark_luma) / luma_range))
        for frame in frames
    ]
    onsets: list[FlashOnset] = []
    frame_index: int
    for frame_index in range(1, len(frames)):
        previous_fraction: float = fractions[frame_index - 1]
        fraction: float = fractions[frame_index]
        if previous_fraction >= threshold_fraction or fraction < threshold_fraction:
            continue
        frame: LumaFrame = frames[frame_index]
        relative_to_midpoint_ns: int = round((0.5 - fraction) * exposure_ns)
        onsets.append(
            FlashOnset(
                time_ns=frame.midpoint_ns + relative_to_midpoint_ns,
                frame_midpoint_ns=frame.midpoint_ns,
                luma_fraction=fraction,
            )
        )
    return onsets


def compare_flash_onsets(
    onsets_by_node: dict[str, Sequence[int]],
    offsets_by_node: dict[str, int],
    *,
    threshold_ns: int = DEFAULT_THRESHOLD_NS,
    target_ns: int = DEFAULT_TARGET_NS,
) -> ProbeResult:
    """Map node onsets to coordinator time and pair each nearest flash.

    Args:
        onsets_by_node: Node-clock flash onset times for each node.
        offsets_by_node: Additive node-to-coordinator clock offsets.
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
    mapped_by_node: dict[str, list[int]] = {
        node_id: sorted(
            onset_ns + offsets_by_node[node_id]
            for onset_ns in onsets_by_node[node_id]
        )
        for node_id in node_ids
    }
    reference_node: str = min(
        node_ids,
        key=lambda node_id: (-len(mapped_by_node[node_id]), node_id),
    )
    used_indices_by_node: dict[str, set[int]] = {
        node_id: set() for node_id in node_ids if node_id != reference_node
    }
    flashes: list[FlashComparison] = []
    reference_onset_ns: int
    for reference_onset_ns in mapped_by_node[reference_node]:
        onset_ns_by_node: dict[str, int] = {reference_node: reference_onset_ns}
        selected_indices: dict[str, int] = {}
        for node_id in node_ids:
            if node_id == reference_node:
                continue
            available_indices: list[int] = [
                index
                for index in range(len(mapped_by_node[node_id]))
                if index not in used_indices_by_node[node_id]
            ]
            if not available_indices:
                break
            selected_index: int = min(
                available_indices,
                key=lambda index: (
                    abs(mapped_by_node[node_id][index] - reference_onset_ns),
                    index,
                ),
            )
            selected_indices[node_id] = selected_index
            onset_ns_by_node[node_id] = mapped_by_node[node_id][selected_index]
        if len(onset_ns_by_node) != len(node_ids):
            continue
        for node_id, selected_index in selected_indices.items():
            used_indices_by_node[node_id].add(selected_index)
        onset_values_ns: list[int] = list(onset_ns_by_node.values())
        flashes.append(
            FlashComparison(
                flash_index=len(flashes) + 1,
                onset_ns_by_node=onset_ns_by_node,
                delta_ns=max(onset_values_ns) - min(onset_values_ns),
            )
        )
    deltas_ns: list[int] = [flash.delta_ns for flash in flashes]
    mean_delta_ns: float = sum(deltas_ns) / len(deltas_ns) if deltas_ns else 0.0
    max_delta_ns: int = max(deltas_ns, default=0)
    has_evidence: bool = bool(flashes)
    return ProbeResult(
        flashes=tuple(flashes),
        mean_delta_ns=mean_delta_ns,
        max_delta_ns=max_delta_ns,
        threshold_ns=threshold_ns,
        target_ns=target_ns,
        passed=has_evidence and max_delta_ns <= threshold_ns,
        target_met=has_evidence and max_delta_ns <= target_ns,
    )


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
    for node_id, node_value in sync_nodes.items():
        if not isinstance(node_id, str) or not isinstance(node_value, dict):
            raise ValueError("sync report node entry is malformed")
        if not bool(node_value.get("synchronized", False)):
            raise ValueError(f"node {node_id} has only arrival-time anchoring")
        offsets_by_node[node_id] = int(node_value["offset_ns"])
        uncertainties_by_node[node_id] = int(node_value["uncertainty_ns"])
    events_by_node_stream: dict[str, dict[str, list[VideoSampleEvent]]] = defaultdict(
        lambda: defaultdict(list)
    )
    recording_directory: Path
    for recording_directory in recording_directories:
        segment_path: Path
        for segment_path in _segment_paths(recording_directory):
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
        frame.midpoint_ns + offsets_by_node[node_id]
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
    for node_id, frames in decoded_by_node.items():
        offset_ns: int = offsets_by_node[node_id]
        window_frames: list[LumaFrame] = [
            frame
            for frame in frames
            if frame.midpoint_ns + offset_ns >= window_start_ns
            and (
                window_end_ns is None
                or frame.midpoint_ns + offset_ns <= window_end_ns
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
        nodes[node_id] = NodeProbeEvidence(
            stream_id=selected_stream_id,
            frame_count=len(window_frames),
            onsets_ns=tuple(onsets_by_node[node_id]),
            offset_ns=offset_ns,
            uncertainty_ns=uncertainties_by_node[node_id],
        )
    comparison: ProbeResult = compare_flash_onsets(
        onsets_by_node,
        offsets_by_node,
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
        "nodes": {
            node_id: {
                "stream_id": node.stream_id,
                "frame_count": node.frame_count,
                "flash_count": len(node.onsets_ns),
                "offset_ms": node.offset_ns / 1_000_000.0,
                "uncertainty_ms": node.uncertainty_ns / 1_000_000.0,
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


def _segment_paths(recording_directory: Path) -> list[Path]:
    """Return accepted MCAP segments in deterministic numeric order."""
    paths: list[Path] = list(recording_directory.glob("*.mcap"))

    def sort_key(path: Path) -> tuple[int, str]:
        """Sort conventional segment names numerically, then arbitrary names."""
        stem_suffix: str = path.stem.removeprefix("segment-")
        return (int(stem_suffix), path.name) if stem_suffix.isdigit() else (2**63 - 1, path.name)

    return sorted(paths, key=sort_key)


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
