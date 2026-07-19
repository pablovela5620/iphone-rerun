"""Pure-logic tests for the multi-node flash synchronization probe."""

from iphone_rerun.sync_probe import LumaFrame, compare_flash_onsets, detect_flash_onsets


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


def test_nearest_flash_pairing_maps_offsets_and_applies_gate() -> None:
    """Mapped nearest onsets produce per-flash, mean, max, and gate evidence."""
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
