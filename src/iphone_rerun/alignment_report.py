"""Human-readable rendering for persisted alignment artifacts."""

from iphone_rerun.alignment import AlignmentArtifact, BoardArtifact


def format_alignment_report(artifact: AlignmentArtifact) -> str:
    """Return a compact human-readable capture alignment summary."""
    board: BoardArtifact = artifact.board
    lines: list[str] = [
        f"capture: {artifact.capture_id}",
        f"schema: {artifact.schema_version}",
        (
            f"board: {board.family} {board.rows}x{board.cols}, scale={board.scale:g}, "
            f"rotation={board.tag_rotation_deg}, hash={board.board_hash}"
        ),
        "nodes:",
    ]
    if not artifact.nodes:
        lines.append("  (none)")
    for node in artifact.nodes:
        lines.append(
            f"  {node.node_id} [{node.lens}, {node.mode}]: {node.state}; "
            f"accepted={node.accepted_count}, rejected={sum(node.rejected_counts.values())}, "
            f"rmse_mean={node.reprojection_rmse.mean_px:.3f}px, "
            f"spread={node.pose_spread.translation_m * 1000.0:.2f}mm/"
            f"{node.pose_spread.rotation_deg:.3f}deg"
        )
        if node.rejected_counts:
            reasons: str = ", ".join(
                f"{reason}={count}" for reason, count in sorted(node.rejected_counts.items())
            )
            lines.append(f"    rejected: {reasons}")
    lines.append("pairwise distances:")
    if not artifact.pairwise_node_distances:
        lines.append("  (none)")
    for distance in artifact.pairwise_node_distances:
        lines.append(
            f"  {distance.node_a} -> {distance.node_b}: {distance.translation_m:.4f}m"
        )
    return "\n".join(lines)
