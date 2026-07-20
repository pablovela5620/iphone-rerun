"""Run the hardware-free end-to-end spatial alignment demonstration."""

import asyncio
from pathlib import Path

import numpy as np
import tyro

from iphone_rerun.synthetic_alignment import (
    SyntheticAlignmentResult,
    alignment_geometries,
    run_synthetic_alignment,
)


def main(
    out_dir: Path = Path("/tmp/iphone-rerun-alignment-demo"),
    timeout_seconds: float = 60.0,
    fps: int = 12,
    frame_count: int = 12,
    min_solves: int = 4,
) -> None:
    """Stream rendered boards through the complete live alignment pipeline."""
    print("Synthetic geometry (board center is the shared world origin):", flush=True)
    for geometry in alignment_geometries():
        position_xyz: np.ndarray = geometry.world_T_rig[:3, 3]
        print(
            f"  {geometry.node_id}: mode={geometry.camera}, "
            f"obliquity={geometry.obliquity_deg:.1f} deg, "
            f"ground-truth xyz={position_xyz.tolist()}",
            flush=True,
        )
    result: SyntheticAlignmentResult = asyncio.run(
        run_synthetic_alignment(
            out_dir=out_dir,
            timeout_seconds=timeout_seconds,
            fps=fps,
            frame_count=frame_count,
            min_solves=min_solves,
        )
    )
    recovered_by_node: dict[str, np.ndarray] = {
        node.node_id: np.asarray(node.world_T_rig_at_freeze, dtype=np.float64)
        for node in result.artifact.nodes
    }
    print(f"Both nodes frozen in {result.elapsed_seconds:.2f} s", flush=True)
    for node_id, error in sorted(result.pose_errors_by_node.items()):
        expected_xyz: np.ndarray = result.ground_truth_by_node[node_id][:3, 3]
        recovered_xyz: np.ndarray = recovered_by_node[node_id][:3, 3]
        print(
            f"  {node_id}: translation error={error.translation_m * 1000.0:.2f} mm, "
            f"rotation error={error.rotation_deg:.3f} deg, "
            f"recovered xyz={recovered_xyz.tolist()}, ground truth xyz={expected_xyz.tolist()}",
            flush=True,
        )
    pairwise_error_m: float = abs(
        result.recovered_pairwise_distance_m - result.expected_pairwise_distance_m
    )
    print(
        f"Pairwise distance: recovered={result.recovered_pairwise_distance_m:.4f} m, "
        f"ground truth={result.expected_pairwise_distance_m:.4f} m, "
        f"error={pairwise_error_m * 1000.0:.2f} mm",
        flush=True,
    )
    print(f"Shared RRD: {result.rrd_path}", flush=True)
    print(f"Alignment JSON: {result.alignment_path}", flush=True)


if __name__ == "__main__":
    tyro.cli(main)
