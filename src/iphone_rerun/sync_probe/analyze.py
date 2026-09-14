"""Compare physical flash events decoded from one or more RRD recordings."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import serde

from iphone_rerun.sync_probe.alignment import ProbeResult, compare_flash_onsets
from iphone_rerun.sync_probe.capture_load import EncodedVideoSample, load_capture, select_stream
from iphone_rerun.sync_probe.luma import FlashOnset, LumaFrame, decode_luma_frames, detect_flash_onsets


@serde.serde
@dataclass(frozen=True, slots=True)
class NodeProbeEvidence:
    """Actual decoded pixels and detected transitions for one camera."""

    stream_id: str
    frame_count: int
    onsets_ns: tuple[int, ...]
    onset_uncertainties_ns: tuple[int, ...]
    region: tuple[float, float, float, float] | None


@serde.serde
@dataclass(frozen=True, slots=True)
class CaptureProbeAnalysis:
    """Recorded-time comparison, not a claim of hardware-triggered exposure."""

    recordings: tuple[str, ...]
    timeline: str
    nodes: dict[str, NodeProbeEvidence]
    comparison: ProbeResult


def analyze_capture(
    paths: Sequence[Path], *, timeline: str = "video", stream_id: str | None = None,
    threshold_fraction: float = 0.5, start_seconds: float = 0.0,
    duration_seconds: float | None = None,
    regions_by_node: dict[str, tuple[float, float, float, float]] | None = None,
) -> CaptureProbeAnalysis:
    """Compare flash timing using the RRD's already synchronized timeline.

    Source-device timestamps are never mistaken for shared timestamps. Physical
    exposure timing is estimated from luma; inspect the reported uncertainty as
    well as the point estimate and retain the source video as evidence.
    """
    loaded: dict[str, dict[str, list[EncodedVideoSample]]] = load_capture(paths, timeline=timeline)
    if len(loaded) < 2:
        raise ValueError("synchronization comparison requires at least two camera nodes")
    selected: dict[str, str] = {node: select_stream(streams, stream_id) for node, streams in loaded.items()}
    regions: dict[str, tuple[float, float, float, float]] = regions_by_node or {}
    decoded: dict[str, list[LumaFrame]] = {
        node: decode_luma_frames(streams[selected[node]], region=regions.get(node)) for node, streams in loaded.items()
    }
    if any(not frames for frames in decoded.values()):
        raise ValueError("a camera has no decodable video frames")
    first: int = min(frames[0].midpoint_ns for frames in decoded.values())
    start: int = first + round(start_seconds * 1_000_000_000)
    end: int | None = None if duration_seconds is None else start + round(duration_seconds * 1_000_000_000)
    nodes: dict[str, NodeProbeEvidence] = {}
    fractions: dict[str, list[float]] = {}
    node: str
    frames: list[LumaFrame]
    for node, frames in decoded.items():
        window: list[LumaFrame] = [frame for frame in frames if frame.midpoint_ns >= start and (end is None or frame.midpoint_ns <= end)]
        onsets: list[FlashOnset] = detect_flash_onsets(window, threshold_fraction=threshold_fraction)
        if not onsets:
            raise ValueError(f"no flash onsets detected for node {node}")
        nodes[node] = NodeProbeEvidence(
            stream_id=selected[node], frame_count=len(window),
            onsets_ns=tuple(onset.time_ns for onset in onsets),
            onset_uncertainties_ns=tuple(onset.uncertainty_ns for onset in onsets),
            region=regions.get(node),
        )
        fractions[node] = [onset.luma_fraction for onset in onsets]
    comparison: ProbeResult = compare_flash_onsets(
        {node: evidence.onsets_ns for node, evidence in nodes.items()},
        {node: 0 for node in nodes},
        onset_uncertainties_by_node={node: evidence.onset_uncertainties_ns for node, evidence in nodes.items()},
        onset_luma_fractions_by_node=fractions,
    )
    return CaptureProbeAnalysis(tuple(str(path) for path in paths), timeline, nodes, comparison)
