"""Tests for recovery-cycle soak assertions."""

import importlib
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS_DIR: Path = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
try:
    soak: ModuleType = importlib.import_module("soak")
finally:
    sys.path.remove(str(SCRIPTS_DIR))


def status(session_id: str, stream_epoch: int) -> object:
    """Build the status fields used by cycle validation."""
    return soak.Status(
        state="streaming",
        session_id=session_id,
        node_id="phone-1",
        stream_epoch=stream_epoch,
        sample_count=100,
        last_frame_age_seconds=0.1,
        written_at=1.0,
    )


def test_app_relaunch_requires_a_different_epoch() -> None:
    """Recovery is not successful if the relaunched app reused its epoch."""
    before: object = status("session-1", 7)
    after: object = status("session-1", 7)

    with pytest.raises(AssertionError, match="epoch did not change"):
        soak.validate_recovery("app-relaunch", before, after)

    soak.validate_recovery("app-relaunch", before, status("session-1", 99))


def test_coordinator_restart_requires_a_different_session() -> None:
    """Recovery is not successful if the coordinator session was reused."""
    before: object = status("session-1", 7)
    after: object = status("session-1", 8)

    with pytest.raises(AssertionError, match="session id did not change"):
        soak.validate_recovery("coordinator-restart", before, after)
