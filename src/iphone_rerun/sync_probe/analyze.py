"""Accepted-capture synchronization probe orchestration."""

from dataclasses import dataclass
from pathlib import Path

import serde

from iphone_rerun.clock_map import ClockSync
from iphone_rerun.samples import VideoSampleEvent
from iphone_rerun.sync_probe.alignment import ProbeResult, compare_flash_onsets, map_node_time_ns
from iphone_rerun.sync_probe.capture_load import CaptureLoad, load_capture, select_stream
from iphone_rerun.sync_probe.luma import FlashOnset, LumaFrame, decode_luma_frames, detect_flash_onsets
from iphone_rerun.sync_report import SyncReport, SyncReportNode


@serde.serde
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


@serde.serde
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
    loaded: CaptureLoad = load_capture(accepted_root, capture_id=capture_id)
    sync_report: SyncReport = loaded.report
    sync_nodes: dict[str, SyncReportNode] = sync_report.nodes
    if not sync_nodes:
        raise ValueError("sync report has no node mappings")
    offsets_by_node: dict[str, int] = {}
    uncertainties_by_node: dict[str, int] = {}
    histories_by_node: dict[str, list[ClockSync]] = {}
    for node_id, node in sync_nodes.items():
        if not node.synchronized:
            raise ValueError(f"node {node_id} has only arrival-time anchoring")
        offsets_by_node[node_id] = node.offset_ns
        uncertainties_by_node[node_id] = node.uncertainty_ns
        histories_by_node[node_id] = node.history
    selected_events_by_node: dict[str, tuple[str, list[VideoSampleEvent]]] = {}
    for node_id in sorted(offsets_by_node):
        streams: dict[str, list[VideoSampleEvent]] = loaded.events_by_node_stream.get(node_id, {})
        selected_stream_id: str = select_stream(streams, stream_id)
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
        map_node_time_ns(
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
            if map_node_time_ns(
                frame.midpoint_ns,
                fallback_offset_ns=offset_ns,
                history=histories_by_node[node_id],
            )
            >= window_start_ns
            and (
                window_end_ns is None
                or map_node_time_ns(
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
        capture_id=sync_report.capture_id,
        session_id=sync_report.session_id,
        nodes=nodes,
        comparison=comparison,
    )
