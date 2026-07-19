"""Tests for coordinator-to-viewer clock synchronization state."""

from iphone_rerun.clock_map import ClockRegistry, ClockSync


def test_clock_registry_stores_replaces_and_clears_sync() -> None:
    """The registry exposes immutable latest sync state per node."""
    registry: ClockRegistry = ClockRegistry()

    assert registry.sync("phone") is None
    registry.set_sync("phone", offset_ns=12, uncertainty_ns=3)
    assert registry.sync("phone") == ClockSync(offset_ns=12, uncertainty_ns=3)
    registry.set_sync("phone", offset_ns=20, uncertainty_ns=4)
    assert registry.sync("phone") == ClockSync(offset_ns=20, uncertainty_ns=4)

    registry.set_sync("other", offset_ns=30, uncertainty_ns=5)
    registry.clear_node("phone")
    assert registry.sync("phone") is None
    assert registry.sync("other") == ClockSync(offset_ns=30, uncertainty_ns=5)

    registry.clear()
    assert registry.sync("other") is None
