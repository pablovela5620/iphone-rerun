"""Analyze the shared video timeline directly from downloaded phone RRD files.

Display the clock at:
https://pablos-4800gt.ilish-ruler.ts.net:8768/iphone-rerun/camera-sync-clock.html
The clock source is scripts/sync_probe_page.html; generated copies belong under
/tmp/fleet-artifacts, not a new local HTTP server.
"""

from dataclasses import dataclass
import json
from pathlib import Path

import tyro

from iphone_rerun.sync_probe import CaptureProbeAnalysis, analyze_capture, write_analysis_json


@dataclass(frozen=True, slots=True)
class Analyze:
    """Compare real flash events from two or more camera recordings."""

    recordings: list[Path]
    """One combined RRD or the individual downloaded phone RRDs."""
    timeline: str = "video"
    """Already synchronized RRD timeline; do not use device-local source time."""
    stream_id: str | None = None
    """Optional entity path suffix selecting one video stream per node."""
    regions_json: Path | None = None
    """JSON mapping node IDs to normalized [left,top,right,bottom] TV crops."""
    start_seconds: float = 0.0
    duration_seconds: float | None = None
    output: Path | None = None
    """Optional JSON evidence report."""


def main() -> None:
    """Decode actual RRD video, report observed timing and its uncertainty."""
    arguments: Analyze = tyro.cli(Analyze)
    regions: dict[str, tuple[float, float, float, float]] | None = None
    if arguments.regions_json is not None:
        values: dict[str, list[float]] = json.loads(arguments.regions_json.read_text())
        if any(len(region) != 4 for region in values.values()):
            raise ValueError("each region must contain left,top,right,bottom")
        regions = {node: (region[0], region[1], region[2], region[3]) for node, region in values.items()}
    result: CaptureProbeAnalysis = analyze_capture(
        arguments.recordings, timeline=arguments.timeline, stream_id=arguments.stream_id,
        start_seconds=arguments.start_seconds, duration_seconds=arguments.duration_seconds,
        regions_by_node=regions,
    )
    if arguments.output is not None:
        write_analysis_json(arguments.output, result)
    print(f"Decoded frames: { {node: evidence.frame_count for node, evidence in result.nodes.items()} }")
    print(f"Matched flashes: {len(result.comparison.flashes)}")
    print(f"Observed maximum: {result.comparison.max_delta_ns / 1e6:.2f} ms")
    print(f"Uncertainty-adjusted maximum: {result.comparison.max_adjusted_delta_ns / 1e6:.2f} ms")
    print("PASS" if result.comparison.passed else "FAIL")
    for reason in result.comparison.failure_reasons:
        print(reason)
    if not result.comparison.passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
