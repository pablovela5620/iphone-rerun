"""Analyze the shared video timeline directly from downloaded phone RRD files."""

import json
from dataclasses import dataclass
from pathlib import Path

import tyro

from iphone_rerun.sync_probe import CaptureProbeAnalysis, analyze_capture, write_analysis_json


@dataclass(frozen=True, slots=True)
class Analyze:
    recordings: list[Path]
    timeline: str = "video"
    stream_id: str | None = None
    regions_json: Path | None = None
    start_seconds: float = 0.0
    duration_seconds: float | None = None
    output: Path | None = None


def main() -> None:
    args: Analyze = tyro.cli(Analyze)
    regions: dict[str, tuple[float, float, float, float]] | None = None
    if args.regions_json is not None:
        vals: dict[str, list[float]] = json.loads(args.regions_json.read_text())
        if any(len(r) != 4 for r in vals.values()):
            raise ValueError("each region must contain left,top,right,bottom")
        regions = {n: (r[0], r[1], r[2], r[3]) for n, r in vals.items()}
    res: CaptureProbeAnalysis = analyze_capture(
        args.recordings, timeline=args.timeline, stream_id=args.stream_id,
        start_seconds=args.start_seconds, duration_seconds=args.duration_seconds, regions_by_node=regions,
    )
    if args.output is not None:
        write_analysis_json(args.output, res)
    print(f"Decoded frames: { {n: e.frame_count for n, e in res.nodes.items()} }")
    print(f"Matched flashes: {len(res.comparison.flashes)}")
    print(f"Observed maximum: {res.comparison.max_delta_ns / 1e6:.2f} ms")
    print(f"Uncertainty-adjusted maximum: {res.comparison.max_adjusted_delta_ns / 1e6:.2f} ms")
    print("PASS" if res.comparison.passed else "FAIL")
    for r in res.comparison.failure_reasons:
        print(r)
    if not res.comparison.passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
