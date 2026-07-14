"""Tests for immutable coordinator domain events."""

from dataclasses import FrozenInstanceError

import pytest

from iphone_rerun.samples import SampleEventBase, VideoSampleEvent


def test_video_sample_inherits_frozen_slotted_identity() -> None:
    """Concrete samples retain immutable shared identity behavior."""
    event: VideoSampleEvent = VideoSampleEvent(
        node_id="phone",
        stream_id="video/rear",
        session_id="session",
        stream_epoch=1,
        sequence=2,
        capture_id=3,
        source_timestamp_ns=4,
        clock_domain_id="clock",
        receive_monotonic=5.0,
        keyframe=True,
        codec_config_id=6,
        payload=b"frame",
        send_timestamp_ns=7,
    )

    assert isinstance(event, SampleEventBase)
    assert not hasattr(event, "__dict__")
    with pytest.raises(FrozenInstanceError):
        event.sequence = 9
