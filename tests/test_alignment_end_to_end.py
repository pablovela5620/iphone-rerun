"""Synthetic real-transport alignment acceptance test."""

from pathlib import Path

import numpy as np
import pytest

from iphone_rerun.alignment import AlignmentArtifact, NodeAlignmentArtifact, load_alignment
from iphone_rerun.apriltag.solve import rotation_error_deg
from iphone_rerun.streams import CameraMode
from iphone_rerun.synthetic_alignment import SyntheticAlignmentResult, run_synthetic_alignment


@pytest.mark.anyio
async def test_synthetic_nodes_freeze_at_known_world_poses_over_loopback(
    tmp_path: Path,
) -> None:
    """Real H.264/gRPC/detection/solve recovers both synthetic rig poses."""
    result: SyntheticAlignmentResult = await run_synthetic_alignment(
        out_dir=tmp_path,
        timeout_seconds=15.0,
        fps=8,
        frame_count=8,
        min_solves=2,
    )

    artifact: AlignmentArtifact = load_alignment(result.alignment_path)
    assert result.rrd_path.stat().st_size > 0
    assert len(artifact.nodes) == 2
    assert {node.state for node in artifact.nodes} == {"frozen"}
    assert {node.mode for node in artifact.nodes} == {
        str(CameraMode.ARKIT),
        str(CameraMode.DUAL),
    }
    arkit_node: NodeAlignmentArtifact = next(
        node for node in artifact.nodes if node.mode == CameraMode.ARKIT
    )
    dual_node: NodeAlignmentArtifact = next(
        node for node in artifact.nodes if node.mode == CameraMode.DUAL
    )
    assert arkit_node.paired_pose_timestamp_ns == arkit_node.frozen_timestamp_ns
    assert dual_node.paired_pose_timestamp_ns is None

    recovered_by_node: dict[str, np.ndarray] = {
        node.node_id: np.asarray(node.world_T_rig_at_freeze, dtype=np.float64)
        for node in artifact.nodes
    }
    for node_id, expected_world_T_rig in result.ground_truth_by_node.items():
        recovered_world_T_rig: np.ndarray = recovered_by_node[node_id]
        assert np.linalg.norm(
            recovered_world_T_rig[:3, 3] - expected_world_T_rig[:3, 3]
        ) < 0.02
        assert rotation_error_deg(
            recovered_world_T_rig[:3, :3], expected_world_T_rig[:3, :3]
        ) < 2.0

    node_a: str
    node_b: str
    node_a, node_b = sorted(result.ground_truth_by_node)
    expected_distance_m: float = float(
        np.linalg.norm(
            result.ground_truth_by_node[node_a][:3, 3]
            - result.ground_truth_by_node[node_b][:3, 3]
        )
    )
    assert len(artifact.pairwise_node_distances) == 1
    assert abs(
        artifact.pairwise_node_distances[0].translation_m - expected_distance_m
    ) < 0.02
