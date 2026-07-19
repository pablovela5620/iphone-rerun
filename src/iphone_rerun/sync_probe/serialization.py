"""Stable synchronization-probe evidence serialization."""

import json
from dataclasses import dataclass
from pathlib import Path

import serde

from iphone_rerun.sync_probe.alignment import ProbeResult
from iphone_rerun.sync_probe.analyze import CaptureProbeAnalysis

_NS_PER_MS: float = 1_000_000.0


@serde.serde
@dataclass(frozen=True, slots=True)
class NodeEvidence:
    """Per-node flash detection and clock-mapping evidence."""

    stream_id: str
    """Video stream that produced the probed frames."""
    frame_count: int
    """Decoded frames inspected for flashes."""
    flash_count: int
    """Detected flash onsets."""
    matched_flash_count: int
    """Onsets matched across nodes."""
    unmatched_flash_count: int
    """Onsets without a cross-node partner."""
    offset_ms: float
    """Node clock offset applied by the coordinator mapping."""
    mapping_uncertainty_ms: float
    """Clock-mapping uncertainty bound."""
    exposure_timing_uncertainty_ms: list[float]
    """Per-onset refined exposure timing uncertainty."""


@serde.serde
@dataclass(frozen=True, slots=True)
class FlashEvidence:
    """One cross-node matched flash and its timing agreement."""

    flash: int
    """Monotonic index of the matched flash."""
    onset_ms_by_node: dict[str, float]
    """Refined onset time per node."""
    delta_ms: float
    """Raw cross-node onset disagreement."""
    combined_uncertainty_ms: float
    """Summed onset uncertainty of the matched pair."""
    adjusted_delta_ms: float
    """Disagreement after subtracting measurement uncertainty."""


@serde.serde
@dataclass(frozen=True, slots=True)
class ProbeEvidence:
    """Complete stable PR-evidence document for one probed capture."""

    capture_id: str
    """Probed capture identifier."""
    session_id: str
    """Coordinator session that produced the capture."""
    threshold_ms: float
    """Pass gate on adjusted cross-node disagreement."""
    target_ms: float
    """Aspirational agreement target."""
    passed: bool
    """Whether every matched flash met the gate."""
    target_met: bool
    """Whether every matched flash met the target."""
    mean_delta_ms: float
    """Mean raw disagreement over matched flashes."""
    max_delta_ms: float
    """Worst raw disagreement over matched flashes."""
    mean_adjusted_delta_ms: float
    """Mean uncertainty-adjusted disagreement."""
    max_adjusted_delta_ms: float
    """Worst uncertainty-adjusted disagreement."""
    pairing_window_ms: float
    """Half-period window used to match onsets across nodes."""
    required_matches: int
    """Minimum matched flashes for coverage."""
    coverage_passed: bool
    """Whether enough flashes matched for a trustworthy verdict."""
    failure_reasons: list[str]
    """Stable reasons when the probe failed."""
    nodes: dict[str, NodeEvidence]
    """Per-node evidence keyed by node id."""
    flashes: list[FlashEvidence]
    """Every cross-node matched flash in order."""


def probe_evidence(analysis: CaptureProbeAnalysis) -> ProbeEvidence:
    """Convert a capture analysis into the stable typed evidence document."""
    comparison: ProbeResult = analysis.comparison
    return ProbeEvidence(
        capture_id=analysis.capture_id,
        session_id=analysis.session_id,
        threshold_ms=comparison.threshold_ns / _NS_PER_MS,
        target_ms=comparison.target_ns / _NS_PER_MS,
        passed=comparison.passed,
        target_met=comparison.target_met,
        mean_delta_ms=comparison.mean_delta_ns / _NS_PER_MS,
        max_delta_ms=comparison.max_delta_ns / _NS_PER_MS,
        mean_adjusted_delta_ms=comparison.mean_adjusted_delta_ns / _NS_PER_MS,
        max_adjusted_delta_ms=comparison.max_adjusted_delta_ns / _NS_PER_MS,
        pairing_window_ms=comparison.pairing_window_ns / _NS_PER_MS,
        required_matches=comparison.required_matches,
        coverage_passed=comparison.coverage_passed,
        failure_reasons=list(comparison.failure_reasons),
        nodes={
            node_id: NodeEvidence(
                stream_id=node.stream_id,
                frame_count=node.frame_count,
                flash_count=len(node.onsets_ns),
                matched_flash_count=comparison.matched_counts_by_node[node_id],
                unmatched_flash_count=comparison.unmatched_counts_by_node[node_id],
                offset_ms=node.offset_ns / _NS_PER_MS,
                mapping_uncertainty_ms=node.uncertainty_ns / _NS_PER_MS,
                exposure_timing_uncertainty_ms=[
                    uncertainty_ns / _NS_PER_MS
                    for uncertainty_ns in node.onset_uncertainties_ns
                ],
            )
            for node_id, node in analysis.nodes.items()
        },
        flashes=[
            FlashEvidence(
                flash=flash.flash_index,
                onset_ms_by_node={
                    node_id: onset_ns / _NS_PER_MS
                    for node_id, onset_ns in flash.onset_ns_by_node.items()
                },
                delta_ms=flash.delta_ns / _NS_PER_MS,
                combined_uncertainty_ms=flash.combined_uncertainty_ns / _NS_PER_MS,
                adjusted_delta_ms=flash.adjusted_delta_ns / _NS_PER_MS,
            )
            for flash in comparison.flashes
        ],
    )


def analysis_json(analysis: CaptureProbeAnalysis) -> dict[str, object]:
    """Convert a capture analysis into stable PR-evidence JSON."""
    as_dict: dict[str, object] = serde.to_dict(probe_evidence(analysis))
    return as_dict


def write_analysis_json(path: Path, analysis: CaptureProbeAnalysis) -> None:
    """Write stable, human-readable sync-probe evidence JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # pyserde's own json writer is orjson-backed and cannot produce the stable
    # indented sorted-key evidence bytes, so dump its typed dict with stdlib json.
    path.write_text(json.dumps(analysis_json(analysis), indent=2, sort_keys=True) + "\n")
