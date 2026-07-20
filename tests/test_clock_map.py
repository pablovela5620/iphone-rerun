"""Tests for coordinator-to-viewer clock synchronization state."""

from iphone_rerun.clock_map import ClockRegistry, ClockSync, NodeClockMapper


def test_clock_registry_stores_replaces_and_clears_sync() -> None:
    """The registry exposes immutable latest sync state per node."""
    registry: ClockRegistry = ClockRegistry()

    assert registry.sync("phone") is None
    registry.set_sync("phone", ClockSync(offset_ns=12, uncertainty_ns=3))
    assert registry.sync("phone") == ClockSync(offset_ns=12, uncertainty_ns=3)
    registry.set_sync("phone", ClockSync(offset_ns=20, uncertainty_ns=4))
    assert registry.sync("phone") == ClockSync(offset_ns=20, uncertainty_ns=4)

    registry.set_sync("other", ClockSync(offset_ns=30, uncertainty_ns=5))
    registry.clear_node("phone")
    assert registry.sync("phone") is None
    assert registry.sync("other") == ClockSync(offset_ns=30, uncertainty_ns=5)

    registry.clear()
    assert registry.sync("other") is None


def test_clock_sync_applies_drift_over_thirty_minutes() -> None:
    """Affine projection keeps a 20 ppm clock aligned over a long capture."""
    registry: ClockRegistry = ClockRegistry()
    anchor_coordinator_ns: int = 1_000_000_000
    offset_ns: int = 5_000_000
    registry.set_sync(
        "phone",
        ClockSync(
        anchor_coordinator_ns=anchor_coordinator_ns,
        offset_ns=offset_ns,
        uncertainty_ns=100,
        drift_ppm=20.0,
        ),
    )
    mapping: ClockSync | None = registry.sync("phone")
    assert mapping is not None
    node_at_anchor_ns: int = anchor_coordinator_ns - offset_ns
    future_node_ns: int = node_at_anchor_ns + 30 * 60 * 1_000_000_000
    expected_coordinator_ns: int = (
        anchor_coordinator_ns + 30 * 60 * 1_000_000_000 + 36_000_000
    )

    error_ns: int = abs(
        mapping.coordinator_time_ns(future_node_ns) - expected_coordinator_ns
    )

    assert error_ns < 1_000_000


def test_clock_mapper_owns_synced_projection_and_stable_arrival_fallback() -> None:
    """One mapper applies sync values and retains receive-derived fallback anchors."""
    registry: ClockRegistry = ClockRegistry()
    mapper: NodeClockMapper = NodeClockMapper(registry)

    first = mapper.map_sample("arrival", source_ns=10, receive_ns=100)
    second = mapper.map_sample("arrival", source_ns=30, receive_ns=None)
    registry.set_sync(
        "synced",
        ClockSync(offset_ns=50, uncertainty_ns=7, synchronized=True),
    )
    synced = mapper.map_sample("synced", source_ns=20, receive_ns=None)

    assert (first.coordinator_ns, first.anchored) == (100, True)
    assert (second.coordinator_ns, second.anchored) == (120, True)
    assert (synced.coordinator_ns, synced.uncertainty_ns, synced.anchored) == (
        70,
        7,
        False,
    )
