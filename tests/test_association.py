"""Behavioral tests for capture-id association accounting."""

from dataclasses import replace

from iphone_rerun.association import FrameAssociator
from iphone_rerun.samples import PoseSampleEvent, VideoSampleEvent


def video_event(
    *,
    node_id: str = "phone-1",
    epoch: int = 1,
    capture_id: int = 1,
) -> VideoSampleEvent:
    """Build one domain video event for association tests."""
    return VideoSampleEvent(
        node_id=node_id,
        stream_id="video/arkit",
        session_id="session",
        stream_epoch=epoch,
        sequence=capture_id,
        capture_id=capture_id,
        source_timestamp_ns=1_000_000_000 + capture_id,
        clock_domain_id="mach_absolute",
        keyframe=False,
        codec_config_id=1,
        payload=b"frame",
        send_timestamp_ns=1_001_000_000 + capture_id,
        receive_monotonic=1.0,
    )


def pose_event(
    *,
    node_id: str = "phone-1",
    epoch: int = 1,
    capture_id: int = 1,
) -> PoseSampleEvent:
    """Build one domain pose event for association tests."""
    return PoseSampleEvent(
        node_id=node_id,
        stream_id="pose/arkit",
        session_id="session",
        stream_epoch=epoch,
        sequence=capture_id,
        capture_id=capture_id,
        source_timestamp_ns=1_000_000_000 + capture_id,
        clock_domain_id="mach_absolute",
        translation=(1.0, 2.0, 3.0),
        quaternion_xyzw=(0.0, 0.0, 0.0, 1.0),
        intrinsics_fx_fy_cx_cy=(1500.0, 1500.0, 960.0, 540.0),
        resolution_wh=(1920, 1080),
        receive_monotonic=1.0,
    )


def test_delayed_and_reordered_samples_update_accounting_only() -> None:
    """Exact keys match while unmatched samples remain visible as orphans."""
    associator: FrameAssociator = FrameAssociator()

    associator.add_video(video_event(capture_id=7))
    assert associator.orphan_video_count == 1
    associator.add_pose(pose_event(capture_id=7))
    associator.add_pose(pose_event(capture_id=8))
    associator.add_video(video_event(capture_id=8))

    assert associator.matched_count == 2
    assert associator.orphan_video_count == 0
    assert associator.orphan_pose_count == 0


def test_pending_capacity_counts_evicted_orphans() -> None:
    """Bounded accounting exposes video and pose evictions independently."""
    associator: FrameAssociator = FrameAssociator(max_pending=1)

    associator.add_video(video_event(capture_id=1))
    associator.add_video(video_event(capture_id=2))
    associator.add_pose(pose_event(capture_id=3))
    associator.add_pose(pose_event(capture_id=4))

    assert associator.evicted_video_count == 1
    assert associator.evicted_pose_count == 1
    assert associator.orphan_video_count == 1
    assert associator.orphan_pose_count == 1


def test_duplicate_key_is_counted_without_overwriting_original() -> None:
    """A repeated side cannot replace the sample associated by a later peer."""
    associator: FrameAssociator = FrameAssociator()
    original: VideoSampleEvent = video_event(capture_id=9)
    duplicate: VideoSampleEvent = replace(original, payload=b"wrong-frame")

    associator.add_video(original)
    associator.add_video(duplicate)
    associator.add_pose(pose_event(capture_id=9))

    assert associator.duplicate_video_count == 1
    assert associator.matched_count == 1
    assert associator.last_match is not None
    assert associator.last_match.video is original


def test_nodes_and_epochs_never_cross_associate() -> None:
    """Node-local world resets isolate equal capture ids."""
    associator: FrameAssociator = FrameAssociator()

    associator.add_video(video_event(node_id="phone-1", epoch=1, capture_id=4))
    associator.add_pose(pose_event(node_id="phone-2", epoch=1, capture_id=4))
    associator.add_pose(pose_event(node_id="phone-1", epoch=2, capture_id=4))

    assert associator.matched_count == 0
    assert associator.orphan_video_count == 1
    assert associator.orphan_pose_count == 2
