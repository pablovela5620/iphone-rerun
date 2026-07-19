"""Pure behavior tests for coordinator-to-node clock synchronization."""

import pytest

from iphone_rerun.time_sync import TimeSyncEngine


def test_time_sync_maps_node_clock_onto_coordinator_clock() -> None:
    """The published offset is directly addable to a node source timestamp."""
    engine: TimeSyncEngine = TimeSyncEngine()

    estimate = engine.observe(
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
