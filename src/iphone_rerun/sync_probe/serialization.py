"""Stable synchronization-probe evidence serialization."""

import json
from pathlib import Path

from iphone_rerun.sync_probe.alignment import ProbeResult
from iphone_rerun.sync_probe.analyze import CaptureProbeAnalysis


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
