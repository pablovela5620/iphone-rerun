"""Flash-onset alignment and acceptance-gate arithmetic."""

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from statistics import median
from typing import Final, TypeAlias

import serde

from iphone_rerun.clock_map import ClockSync, MappedTime, NodeClockMapper


DEFAULT_THRESHOLD_NS: Final[int] = 33_000_000
DEFAULT_TARGET_NS: Final[int] = 10_000_000
REFINED_ONSET_RESIDUAL_NS: Final[Fraction] = Fraction(1, 4)
"""Observed-frame-period fraction bounding the measured 5.8-9.1 ms refined error."""
IndexPair: TypeAlias = tuple[int, int]
Alignment: TypeAlias = tuple[IndexPair, ...]


@serde.serde
@dataclass(frozen=True, slots=True)
class FlashComparison:
    """One monotonic flash match present across every analyzed node."""

    flash_index: int
    """One-based flash index in reference-node order."""
    onset_ns_by_node: dict[str, int]
    """Coordinator-mapped onset time for each node."""
    delta_ns: int
    """Difference between the latest and earliest mapped onset."""
    combined_uncertainty_ns: int
    """Mapping uncertainty plus refined residual or unrefined endpoint terms."""
    adjusted_delta_ns: int
    """Observed delta plus combined endpoint uncertainty."""


@dataclass(frozen=True, slots=True)
class _MappedTime:
    """One mapped onset and all timing evidence that travels with it."""

    coordinator_ns: int
    """Projected coordinator monotonic timestamp."""
    uncertainty_ns: int
    """Mapping uncertainty after temporal-gap widening."""
    onset_uncertainty_ns: int = 0
    """Half-frame fallback uncertainty for an unrefined onset."""
    luma_fraction: float | None = None
    """Valid sub-frame luma fraction, or None when refinement was unavailable."""


@dataclass(frozen=True, slots=True)
class NodeFlashTrack:
    """Mapped flash evidence and clock history for one capture node."""

    node_id: str
    """Stable capture node identifier."""
    onsets: tuple[_MappedTime, ...]
    """Coordinator-mapped onsets in timestamp order."""
    clock_history: tuple[ClockSync, ...]
    """Affine clock values published while the capture was active."""

    @property
    def onset_times_ns(self) -> tuple[int, ...]:
        """Return coordinator-mapped onset timestamps in track order."""
        return tuple(onset.coordinator_ns for onset in self.onsets)


@serde.serde
@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Cross-node flash timing evidence and acceptance gates."""

    flashes: tuple[FlashComparison, ...]
    """Complete monotonic onset matches across all nodes."""
    mean_delta_ns: float
    """Mean per-flash cross-node delta."""
    max_delta_ns: int
    """Worst per-flash cross-node delta."""
    mean_adjusted_delta_ns: float
    """Mean cross-node delta including endpoint uncertainties."""
    max_adjusted_delta_ns: int
    """Worst cross-node delta including endpoint uncertainties."""
    threshold_ns: int
    """Maximum accepted cross-node delta."""
    target_ns: int
    """Desired cross-node timing target."""
    pairing_window_ns: int
    """Maximum distance allowed by monotonic flash alignment."""
    matched_counts_by_node: dict[str, int]
    """Monotonic pair count retained for each node."""
    unmatched_counts_by_node: dict[str, int]
    """Observed flashes not retained by monotonic pairing."""
    required_matches: int
    """Minimum complete comparisons required by the coverage gate."""
    coverage_passed: bool
    """Whether every node covers at least 80 percent of the largest sequence."""
    failure_reasons: tuple[str, ...]
    """Human-readable reasons for a failed acceptance verdict."""
    passed: bool
    """Whether timing and coverage both pass the acceptance gate."""
    target_met: bool
    """Whether at least one match exists and the maximum meets the target."""


def compare_flash_onsets(
    onsets_by_node: dict[str, Sequence[int]],
    offsets_by_node: dict[str, int],
    *,
    histories_by_node: dict[str, Sequence[ClockSync]] | None = None,
    uncertainties_by_node: dict[str, int] | None = None,
    onset_uncertainties_by_node: dict[str, Sequence[int]] | None = None,
    onset_luma_fractions_by_node: dict[str, Sequence[float | None]] | None = None,
    threshold_ns: int = DEFAULT_THRESHOLD_NS,
    target_ns: int = DEFAULT_TARGET_NS,
) -> ProbeResult:
    """Map node onsets and align flashes monotonically within half a period.

    Args:
        onsets_by_node: Node-clock flash onset times for each node.
        offsets_by_node: Additive node-to-coordinator clock offsets.
        histories_by_node: Affine mappings published during the capture.
        uncertainties_by_node: Final mapping uncertainty fallback for each node.
        onset_uncertainties_by_node: Exposure-timing uncertainty for each onset.
        onset_luma_fractions_by_node: Valid sub-frame fractions, or None per
            onset when refinement was unavailable.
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
    histories: dict[str, Sequence[ClockSync]] = histories_by_node or {}
    fallback_uncertainties: dict[str, int] = uncertainties_by_node or {}
    onset_uncertainties: dict[str, Sequence[int]] = onset_uncertainties_by_node or {}
    onset_luma_fractions: dict[str, Sequence[float | None]] = (
        onset_luma_fractions_by_node or {}
    )
    tracks_by_node: dict[str, NodeFlashTrack] = {}
    for node_id in node_ids:
        node_onset_uncertainties: Sequence[int] = onset_uncertainties.get(
            node_id,
            [0] * len(onsets_by_node[node_id]),
        )
        if len(node_onset_uncertainties) != len(onsets_by_node[node_id]):
            raise ValueError(f"onset uncertainty count does not match {node_id}")
        node_luma_fractions: Sequence[float | None] = onset_luma_fractions.get(
            node_id,
            [None] * len(onsets_by_node[node_id]),
        )
        if len(node_luma_fractions) != len(onsets_by_node[node_id]):
            raise ValueError(f"onset luma fraction count does not match {node_id}")
        clock_history: tuple[ClockSync, ...] = tuple(histories.get(node_id, ()))
        mapped_onsets: list[_MappedTime] = []
        onset_ns: int
        onset_uncertainty_ns: int
        luma_fraction: float | None
        for onset_ns, onset_uncertainty_ns, luma_fraction in zip(
            onsets_by_node[node_id],
            node_onset_uncertainties,
            node_luma_fractions,
            strict=True,
        ):
            mapped: _MappedTime = _map_node_time(
                onset_ns,
                fallback_offset_ns=offsets_by_node[node_id],
                fallback_uncertainty_ns=fallback_uncertainties.get(node_id, 0),
                history=clock_history,
            )
            mapped_onsets.append(
                _MappedTime(
                    coordinator_ns=mapped.coordinator_ns,
                    uncertainty_ns=mapped.uncertainty_ns,
                    onset_uncertainty_ns=onset_uncertainty_ns,
                    luma_fraction=luma_fraction,
                )
            )
        tracks_by_node[node_id] = NodeFlashTrack(
            node_id=node_id,
            onsets=tuple(
                sorted(mapped_onsets, key=lambda mapped: mapped.coordinator_ns)
            ),
            clock_history=clock_history,
        )
    cadence_intervals_ns: list[int] = [
        right_ns - left_ns
        for track in tracks_by_node.values()
        for left_ns, right_ns in zip(track.onset_times_ns, track.onset_times_ns[1:])
        if right_ns > left_ns
    ]
    pairing_window_ns: int = (
        round(median(cadence_intervals_ns)) // 2
        if cadence_intervals_ns
        else threshold_ns
    )
    reference_node: str = min(
        node_ids,
        key=lambda node_id: (-len(tracks_by_node[node_id].onsets), node_id),
    )
    reference_track: NodeFlashTrack = tracks_by_node[reference_node]
    aligned_by_node: dict[str, dict[int, int]] = {
        node_id: dict(
            _align_flash_sequences(
                reference_track.onset_times_ns,
                tracks_by_node[node_id].onset_times_ns,
                max_distance_ns=pairing_window_ns,
            )
        )
        for node_id in node_ids
        if node_id != reference_node
    }
    flashes: list[FlashComparison] = []
    reference_index: int
    reference_onset: _MappedTime
    for reference_index, reference_onset in enumerate(reference_track.onsets):
        selected_by_node: dict[str, _MappedTime] = {
            reference_node: reference_onset
        }
        for node_id in node_ids:
            if node_id == reference_node:
                continue
            selected_index: int | None = aligned_by_node[node_id].get(reference_index)
            if selected_index is None:
                break
            selected_by_node[node_id] = tracks_by_node[node_id].onsets[selected_index]
        if len(selected_by_node) != len(node_ids):
            continue
        onset_ns_by_node: dict[str, int] = {
            node_id: onset.coordinator_ns
            for node_id, onset in selected_by_node.items()
        }
        onset_values_ns: list[int] = list(onset_ns_by_node.values())
        mapping_uncertainties_ns: list[int] = sorted(
            (onset.uncertainty_ns for onset in selected_by_node.values()),
            reverse=True,
        )
        mapping_uncertainty_ns: int = sum(mapping_uncertainties_ns[:2])
        if all(onset.luma_fraction is not None for onset in selected_by_node.values()):
            frame_period_ns: int = max(
                onset.onset_uncertainty_ns for onset in selected_by_node.values()
            ) * 2
            onset_residual_ns: int = round(
                frame_period_ns * REFINED_ONSET_RESIDUAL_NS
            )
        else:
            unrefined_uncertainties_ns: list[int] = sorted(
                (
                    onset.onset_uncertainty_ns
                    for onset in selected_by_node.values()
                    if onset.luma_fraction is None
                ),
                reverse=True,
            )
            onset_residual_ns = sum(unrefined_uncertainties_ns[:2])
        combined_uncertainty_ns: int = mapping_uncertainty_ns + onset_residual_ns
        delta_ns: int = max(onset_values_ns) - min(onset_values_ns)
        flashes.append(
            FlashComparison(
                flash_index=len(flashes) + 1,
                onset_ns_by_node=onset_ns_by_node,
                delta_ns=delta_ns,
                combined_uncertainty_ns=combined_uncertainty_ns,
                adjusted_delta_ns=delta_ns + combined_uncertainty_ns,
            )
        )
    deltas_ns: list[int] = [flash.delta_ns for flash in flashes]
    adjusted_deltas_ns: list[int] = [flash.adjusted_delta_ns for flash in flashes]
    mean_delta_ns: float = sum(deltas_ns) / len(deltas_ns) if deltas_ns else 0.0
    max_delta_ns: int = max(deltas_ns, default=0)
    mean_adjusted_delta_ns: float = (
        sum(adjusted_deltas_ns) / len(adjusted_deltas_ns)
        if adjusted_deltas_ns
        else 0.0
    )
    max_adjusted_delta_ns: int = max(adjusted_deltas_ns, default=0)
    has_evidence: bool = bool(flashes)
    max_flash_count: int = max(
        len(track.onsets) for track in tracks_by_node.values()
    )
    required_matches: int = (4 * max_flash_count + 4) // 5
    pair_counts_by_node: dict[str, int] = {
        node_id: len(alignment)
        for node_id, alignment in aligned_by_node.items()
    }
    reference_match_count: int = min(
        pair_counts_by_node.values(),
        default=len(reference_track.onsets),
    )
    matched_counts_by_node: dict[str, int] = {
        node_id: (
            reference_match_count
            if node_id == reference_node
            else pair_counts_by_node[node_id]
        )
        for node_id in node_ids
    }
    unmatched_counts_by_node: dict[str, int] = {
        node_id: len(tracks_by_node[node_id].onsets) - matched_counts_by_node[node_id]
        for node_id in node_ids
    }
    coverage_passed: bool = (
        has_evidence
        and all(
            matched_count >= required_matches
            for matched_count in matched_counts_by_node.values()
        )
    )
    failure_reasons: list[str] = []
    if not coverage_passed:
        coverage_details: str = "; ".join(
            f"{node_id} matched {matched_counts_by_node[node_id]}/{max_flash_count}"
            for node_id in node_ids
        )
        failure_reasons.append(f"coverage below 80%: {coverage_details}")
    if has_evidence and max_adjusted_delta_ns > threshold_ns:
        failure_reasons.append(
            f"timing plus uncertainty {max_adjusted_delta_ns / 1_000_000.0:.2f} ms exceeds "
            f"{threshold_ns / 1_000_000.0:.2f} ms gate"
        )
    return ProbeResult(
        flashes=tuple(flashes),
        mean_delta_ns=mean_delta_ns,
        max_delta_ns=max_delta_ns,
        mean_adjusted_delta_ns=mean_adjusted_delta_ns,
        max_adjusted_delta_ns=max_adjusted_delta_ns,
        threshold_ns=threshold_ns,
        target_ns=target_ns,
        pairing_window_ns=pairing_window_ns,
        matched_counts_by_node=matched_counts_by_node,
        unmatched_counts_by_node=unmatched_counts_by_node,
        required_matches=required_matches,
        coverage_passed=coverage_passed,
        failure_reasons=tuple(failure_reasons),
        passed=coverage_passed and max_adjusted_delta_ns <= threshold_ns,
        target_met=coverage_passed and max_adjusted_delta_ns <= target_ns,
    )


def _align_flash_sequences(
    reference_ns: Sequence[int],
    candidate_ns: Sequence[int],
    *,
    max_distance_ns: int,
) -> Alignment:
    """Maximize monotonic matches, then minimize their total time distance."""
    empty: tuple[int, int, Alignment] = (0, 0, ())
    table: list[list[tuple[int, int, Alignment]]] = [
        [empty for _candidate in range(len(candidate_ns) + 1)]
        for _reference in range(len(reference_ns) + 1)
    ]
    reference_count: int
    candidate_count: int
    for reference_count in range(1, len(reference_ns) + 1):
        for candidate_count in range(1, len(candidate_ns) + 1):
            options: list[tuple[int, int, Alignment]] = [
                table[reference_count - 1][candidate_count],
                table[reference_count][candidate_count - 1],
            ]
            distance_ns: int = abs(
                reference_ns[reference_count - 1]
                - candidate_ns[candidate_count - 1]
            )
            if distance_ns <= max_distance_ns:
                previous: tuple[int, int, Alignment] = table[reference_count - 1][candidate_count - 1]
                options.append(
                    (
                        previous[0] + 1,
                        previous[1] + distance_ns,
                        previous[2] + ((reference_count - 1, candidate_count - 1),),
                    )
                )
            table[reference_count][candidate_count] = min(
                options,
                key=lambda option: (-option[0], option[1], option[2]),
            )
    return table[-1][-1][2]


def _map_node_time(
    node_time_ns: int,
    *,
    fallback_offset_ns: int,
    fallback_uncertainty_ns: int,
    history: Sequence[ClockSync],
) -> _MappedTime:
    """Map one node timestamp with the affine estimate valid at that instant."""
    mapped: MappedTime = NodeClockMapper.map_history_sample(
        node_time_ns,
        fallback_sync=ClockSync(
            offset_ns=fallback_offset_ns,
            uncertainty_ns=fallback_uncertainty_ns,
            synchronized=True,
        ),
        history=history,
    )
    return _MappedTime(
        coordinator_ns=mapped.coordinator_ns,
        uncertainty_ns=mapped.uncertainty_ns,
    )


def map_node_time_ns(
    node_time_ns: int,
    *,
    fallback_offset_ns: int,
    history: Sequence[ClockSync],
) -> int:
    """Map one node timestamp when only its projected time is needed."""
    mapped: _MappedTime = _map_node_time(
        node_time_ns,
        fallback_offset_ns=fallback_offset_ns,
        fallback_uncertainty_ns=0,
        history=history,
    )
    return mapped.coordinator_ns
