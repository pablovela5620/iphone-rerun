"""Pure behavior tests for coordinator-to-node clock synchronization."""

import pytest

from iphone_rerun.time_sync import (
    TIME_SYNC_MAX_SAMPLE_AGE,
    TimeSyncEngine,
    TimeSyncEstimate,
)


def test_time_sync_maps_node_clock_onto_coordinator_clock() -> None:
    """The published offset is directly addable to a node source timestamp."""
    engine: TimeSyncEngine = TimeSyncEngine()

    estimate: TimeSyncEstimate = engine.observe(
        coordinator_send_ns=1_000,
        node_receive_ns=1_600,
        node_send_ns=1_620,
        coordinator_receive_ns=1_220,
        refresh_id=0,
    )

    assert estimate.offset_ns == -500
    assert estimate.rtt_ns == 200
    assert estimate.uncertainty_ns == 100
    assert estimate.rtt_min_ms == pytest.approx(0.0002)
    assert estimate.drift_ppm == 0.0
    assert estimate.samples == 1
    assert estimate.synchronized is True


def test_time_sync_minimum_rtt_sample_wins_with_asymmetric_delay() -> None:
    """A lower-RTT probe replaces a noisier asymmetric-delay estimate."""
    engine: TimeSyncEngine = TimeSyncEngine()
    noisy = engine.observe(1_000, 1_540, 1_560, 1_220, refresh_id=0)
    winning = engine.observe(2_000, 2_550, 2_570, 2_120, refresh_id=0)

    assert noisy.offset_ns == -440
    assert winning.offset_ns == -500
    assert winning.rtt_ns == 100
    assert winning.uncertainty_ns == 50
    assert winning.samples == 2


def test_time_sync_drift_uses_distinct_refresh_points() -> None:
    """Burst probes share one point and periodic refreshes establish drift."""
    engine: TimeSyncEngine = TimeSyncEngine()
    engine.observe(0, 600, 620, 220, refresh_id=0)
    burst_estimate = engine.observe(100, 650, 670, 220, refresh_id=0)
    drift_estimate = engine.observe(
        1_000_000_000,
        1_000_000_700,
        1_000_000_720,
        1_000_000_220,
        refresh_id=1,
    )

    assert burst_estimate.drift_ppm == 0.0
    assert drift_estimate.drift_ppm == pytest.approx(-0.1)


def test_time_sync_window_discards_old_samples() -> None:
    """The engine bounds samples and recomputes the winning minimum RTT."""
    engine: TimeSyncEngine = TimeSyncEngine(window_size=2)
    first = engine.observe(0, 600, 620, 220, refresh_id=0)
    engine.observe(1_000, 1_560, 1_580, 1_220, refresh_id=1)
    latest = engine.observe(2_000, 2_570, 2_590, 2_220, refresh_id=2)

    assert first.offset_ns == -500
    assert latest.samples == 2
    assert latest.offset_ns == -460


def test_time_sync_minimum_rtt_winner_is_selected_from_fresh_samples() -> None:
    """An ancient low-RTT probe cannot freeze the published offset."""
    engine: TimeSyncEngine = TimeSyncEngine()
    engine.observe(0, -95, -95, 10, refresh_id=0)
    fresh_start_ns: int = TIME_SYNC_MAX_SAMPLE_AGE + 1_000

    estimate: TimeSyncEstimate = engine.observe(
        fresh_start_ns,
        fresh_start_ns - 150,
        fresh_start_ns - 150,
        fresh_start_ns + 100,
        refresh_id=1,
    )

    assert estimate.offset_ns == 200
    assert estimate.rtt_ns == 100


def test_time_sync_stale_window_inflates_uncertainty_by_drift_bound() -> None:
    """A window without fresh probes reports age-derived uncertainty."""
    engine: TimeSyncEngine = TimeSyncEngine()
    initial: TimeSyncEstimate = engine.observe(0, 5, 5, 10, refresh_id=0)

    stale: TimeSyncEstimate = engine.estimate(
        coordinator_now_ns=TIME_SYNC_MAX_SAMPLE_AGE + 1_000_000_005
    )

    assert stale.offset_ns == initial.offset_ns
    assert stale.uncertainty_ns > initial.uncertainty_ns


def test_time_sync_two_sample_step_resets_the_estimator_window() -> None:
    """Two confirmed offset jumps discard pre-sleep clock observations."""
    engine: TimeSyncEngine = TimeSyncEngine()
    engine.observe(0, 5, 5, 10, refresh_id=0)
    stepped_offset_ns: int = 10_000_000
    first_start_ns: int = 1_000_000_000
    engine.observe(
        first_start_ns,
        first_start_ns + 50 - stepped_offset_ns,
        first_start_ns + 50 - stepped_offset_ns,
        first_start_ns + 100,
        refresh_id=1,
    )
    second_start_ns: int = 2_000_000_000

    estimate: TimeSyncEstimate = engine.observe(
        second_start_ns,
        second_start_ns + 50 - stepped_offset_ns,
        second_start_ns + 50 - stepped_offset_ns,
        second_start_ns + 100,
        refresh_id=2,
    )

    assert estimate.offset_ns == stepped_offset_ns
    assert estimate.samples == 2
