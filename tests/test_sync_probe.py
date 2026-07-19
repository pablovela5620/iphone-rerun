"""Pure-logic tests for the multi-node flash synchronization probe."""

import pytest

from iphone_rerun.sync_probe import (
    FlashOnset,
    LumaFrame,
    compare_flash_onsets,
    detect_flash_onsets,
)
from iphone_rerun.sync_report import SyncHistoryEntry


def test_flash_onset_uses_partial_exposure_luma_for_sub_frame_time() -> None:
    """A partially bright frame locates onset relative to its midpoint."""
    frames: list[LumaFrame] = [
        LumaFrame(midpoint_ns=0, mean_luma=10.0),
        LumaFrame(midpoint_ns=40_000_000, mean_luma=10.0),
        LumaFrame(midpoint_ns=80_000_000, mean_luma=70.0),
        LumaFrame(midpoint_ns=120_000_000, mean_luma=110.0),
        LumaFrame(midpoint_ns=160_000_000, mean_luma=10.0),
    ]

    onsets = detect_flash_onsets(frames)

    assert len(onsets) == 1
    assert onsets[0].frame_midpoint_ns == 80_000_000
    assert onsets[0].luma_fraction == 0.6
    assert onsets[0].time_ns == 76_000_000
    assert onsets[0].uncertainty_ns == 20_000_000


def test_flash_onsets_ignore_dark_startup_frames() -> None:
    """Startup exposure ramps do not obscure repeated flashes."""
    frame_period_ns: int = 1_000_000_000 // 30
    flash_start_indices: list[int] = [
        40 + 60 * flash_index for flash_index in range(6)
    ]
    luma_values: list[float] = [10.0] * 20 + [
        111.0 + (index % 7 - 3) * 3.75 for index in range(360)
    ]
    flash_start_index: int
    for flash_start_index in flash_start_indices:
        luma_values[flash_start_index : flash_start_index + 6] = [149.0] * 6
    frames: list[LumaFrame] = [
        LumaFrame(midpoint_ns=index * frame_period_ns, mean_luma=mean_luma)
        for index, mean_luma in enumerate(luma_values)
    ]

    onsets: list[FlashOnset] = detect_flash_onsets(frames)

    assert [onset.frame_midpoint_ns for onset in onsets] == [
        index * frame_period_ns for index in flash_start_indices
    ]


def test_flash_onsets_report_no_usable_contrast() -> None:
    """A flat capture fails explicitly instead of yielding zero onsets."""
    frames: list[LumaFrame] = [
        LumaFrame(midpoint_ns=index * 40_000_000, mean_luma=111.0 + index % 3)
        for index in range(30)
    ]

    with pytest.raises(ValueError, match="no usable flash contrast"):
        detect_flash_onsets(frames)


def test_flash_alignment_maps_offsets_and_applies_gate() -> None:
    """Mapped onsets produce per-flash, mean, max, and gate evidence."""
    result = compare_flash_onsets(
        onsets_by_node={
            "phone-a": [1_000_000_000, 3_000_000_000],
            "phone-b": [980_000_000, 2_940_000_000],
        },
        offsets_by_node={"phone-a": 0, "phone-b": 20_000_000},
    )

    assert [comparison.delta_ns for comparison in result.flashes] == [0, 40_000_000]
    assert result.mean_delta_ns == 20_000_000.0
    assert result.max_delta_ns == 40_000_000
    assert not result.passed
    assert not result.target_met


def test_flash_pairing_applies_the_mapping_valid_at_each_onset() -> None:
    """An offset step does not retroactively move pre-step flashes."""
    result = compare_flash_onsets(
        onsets_by_node={
            "phone-a": [900_000_000, 2_700_000_000],
            "phone-b": [950_000_000, 2_950_000_000],
        },
        offsets_by_node={"phone-a": 300_000_000, "phone-b": 50_000_000},
        histories_by_node={
            "phone-a": [
                SyncHistoryEntry(
                    coordinator_ns=0,
                    offset_ns=100_000_000,
                    uncertainty_ns=1_000_000,
                    drift_ppm=0.0,
                ),
                SyncHistoryEntry(
                    coordinator_ns=2_500_000_000,
                    offset_ns=300_000_000,
                    uncertainty_ns=1_000_000,
                    drift_ppm=0.0,
                ),
            ],
            "phone-b": [
                SyncHistoryEntry(
                    coordinator_ns=0,
                    offset_ns=50_000_000,
                    uncertainty_ns=1_000_000,
                    drift_ppm=0.0,
                )
            ],
        },
    )

    assert [comparison.delta_ns for comparison in result.flashes] == [0, 0]


def test_flash_mapping_extrapolates_drift_from_the_selected_anchor() -> None:
    """The selected history entry applies its affine drift term."""
    result = compare_flash_onsets(
        onsets_by_node={
            "phone-a": [1_900_000_000],
            "phone-b": [2_000_100_000],
        },
        offsets_by_node={"phone-a": 100_000_000, "phone-b": 0},
        histories_by_node={
            "phone-a": [
                SyncHistoryEntry(
                    coordinator_ns=1_000_000_000,
                    offset_ns=100_000_000,
                    uncertainty_ns=0,
                    drift_ppm=100.0,
                )
            ]
        },
    )

    assert result.flashes[0].delta_ns == 0


def test_flash_mapping_widens_uncertainty_before_first_history_entry() -> None:
    """Cross-gap fallback carries age-based drift uncertainty into the gate."""
    result = compare_flash_onsets(
        onsets_by_node={"phone-a": [1_000_000_000], "phone-b": [1_000_000_000]},
        offsets_by_node={"phone-a": 0, "phone-b": 0},
        uncertainties_by_node={"phone-a": 1_000_000, "phone-b": 1_000_000},
        histories_by_node={
            "phone-a": [
                SyncHistoryEntry(
                    coordinator_ns=2_000_000_000,
                    offset_ns=0,
                    uncertainty_ns=1_000_000,
                    drift_ppm=0.0,
                )
            ]
        },
    )

    assert result.flashes[0].combined_uncertainty_ns == 2_050_000


def test_missed_flash_alignment_avoids_false_pair_and_fails_coverage() -> None:
    """A missing flash stays unmatched instead of creating a one-period delta."""
    result = compare_flash_onsets(
        onsets_by_node={
            "phone-a": [0, 1_000_000_000, 2_000_000_000, 3_000_000_000],
            "phone-b": [0, 2_020_000_000, 3_020_000_000],
        },
        offsets_by_node={"phone-a": 0, "phone-b": 0},
    )

    assert [comparison.delta_ns for comparison in result.flashes] == [
        0,
        20_000_000,
        20_000_000,
    ]
    assert result.unmatched_counts_by_node == {"phone-a": 1, "phone-b": 0}
    assert result.required_matches == 4
    assert not result.coverage_passed
    assert not result.passed
    assert result.failure_reasons == (
        "coverage below 80%: phone-a matched 3/4; phone-b matched 3/4",
    )


def test_mapping_uncertainty_pushes_borderline_delta_over_gate() -> None:
    """The acceptance and target gates include both endpoint uncertainties."""
    result = compare_flash_onsets(
        onsets_by_node={"phone-a": [1_000_000_000], "phone-b": [1_030_000_000]},
        offsets_by_node={"phone-a": 0, "phone-b": 0},
        uncertainties_by_node={"phone-a": 2_000_000, "phone-b": 2_000_000},
    )

    assert result.flashes[0].delta_ns == 30_000_000
    assert result.flashes[0].combined_uncertainty_ns == 4_000_000
    assert result.flashes[0].adjusted_delta_ns == 34_000_000
    assert result.max_adjusted_delta_ns == 34_000_000
    assert not result.passed
    assert not result.target_met
    assert result.failure_reasons == (
        "timing plus uncertainty 34.00 ms exceeds 33.00 ms gate",
    )


def test_refined_onset_pair_uses_one_quarter_frame_residual() -> None:
    """Refined onsets can pass the gate and are judged on adjusted timing."""
    result = compare_flash_onsets(
        onsets_by_node={"phone-a": [1_000_000_000], "phone-b": [1_003_600_000]},
        offsets_by_node={"phone-a": 0, "phone-b": 0},
        uncertainties_by_node={"phone-a": 2_500_000, "phone-b": 2_500_000},
        onset_uncertainties_by_node={
            "phone-a": [16_666_666],
            "phone-b": [16_666_666],
        },
        onset_luma_fractions_by_node={
            "phone-a": [0.6],
            "phone-b": [0.7],
        },
    )

    assert result.max_delta_ns == 3_600_000
    assert result.flashes[0].combined_uncertainty_ns == 13_333_333
    assert result.max_adjusted_delta_ns == 16_933_333
    assert result.passed
    assert not result.target_met


def test_refined_onset_pair_can_meet_target_on_adjusted_timing() -> None:
    """The target uses the refined residual and mapping uncertainty."""
    result = compare_flash_onsets(
        onsets_by_node={"phone-a": [1_000_000_000], "phone-b": [1_000_500_000]},
        offsets_by_node={"phone-a": 0, "phone-b": 0},
        uncertainties_by_node={"phone-a": 250_000, "phone-b": 250_000},
        onset_uncertainties_by_node={
            "phone-a": [16_666_666],
            "phone-b": [16_666_666],
        },
        onset_luma_fractions_by_node={
            "phone-a": [0.6],
            "phone-b": [0.7],
        },
    )

    assert result.max_delta_ns == 500_000
    assert result.max_adjusted_delta_ns == 9_333_333
    assert result.target_met


def test_unrefined_onsets_keep_half_frame_per_endpoint() -> None:
    """Missing luma fractions retain conservative endpoint uncertainty."""
    result = compare_flash_onsets(
        onsets_by_node={"phone-a": [1_000_000_000], "phone-b": [1_000_000_000]},
        offsets_by_node={"phone-a": 0, "phone-b": 0},
        onset_uncertainties_by_node={
            "phone-a": [16_000_000],
            "phone-b": [16_000_000],
        },
        onset_luma_fractions_by_node={
            "phone-a": [None],
            "phone-b": [None],
        },
    )

    assert result.max_delta_ns == 0
    assert result.flashes[0].combined_uncertainty_ns == 32_000_000
    assert result.max_adjusted_delta_ns == 32_000_000
