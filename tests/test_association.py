"""Behavioral tests for capture-id association accounting."""

from dataclasses import replace

from iphone_rerun.association import DepthBackfill, FrameAssociator
from iphone_rerun.samples import (
    ArkitPoseEvent,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    VideoSampleEvent,
)
from iphone_rerun.streams import CONFIDENCE_ARKIT, DEPTH_ARKIT, POSE_ARKIT, VIDEO_ULTRAWIDE


def video_event(
    *,
    node_id: str = "phone-1",
    epoch: int = 1,
    capture_id: int = 1,
) -> VideoSampleEvent:
    """Build one domain video event for association tests."""
    return VideoSampleEvent(
        node_id=node_id,
        stream_id=VIDEO_ULTRAWIDE,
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
) -> ArkitPoseEvent:
    """Build one domain pose event for association tests."""
    return ArkitPoseEvent(
        node_id=node_id,
        stream_id=POSE_ARKIT,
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


def depth_event(*, epoch: int = 1, capture_id: int = 1) -> DepthSampleEvent:
    """Build one depth event for association tests."""
    return DepthSampleEvent(
        node_id="phone-1", stream_id=DEPTH_ARKIT, session_id="session",
        stream_epoch=epoch, sequence=capture_id, capture_id=capture_id,
        source_timestamp_ns=1_000_000_000 + capture_id,
        clock_domain_id="mach_absolute", receive_monotonic=1.0,
        width=1, height=1, row_stride_bytes=2, unit_scale=0.001,
        invalid_value=0, data=b"\xe8\x03",
    )


def confidence_event(*, epoch: int = 1, capture_id: int = 1) -> ConfidenceSampleEvent:
    """Build one confidence event for association tests."""
    return ConfidenceSampleEvent(
        node_id="phone-1", stream_id=CONFIDENCE_ARKIT, session_id="session",
        stream_epoch=epoch, sequence=capture_id, capture_id=capture_id,
        source_timestamp_ns=1_000_000_000 + capture_id,
        clock_domain_id="mach_absolute", receive_monotonic=1.0,
        width=1, height=1, row_stride_bytes=1, data=b"\x02",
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


def test_depth_and_confidence_join_pose_only_by_exact_capture_key() -> None:
    """Confidence cannot attach to a different depth capture or epoch."""
    associator: FrameAssociator = FrameAssociator()
    associator.add_depth(depth_event(capture_id=5))
    associator.add_confidence(confidence_event(capture_id=6))
    associator.add_confidence(confidence_event(epoch=2, capture_id=5))
    backfill: DepthBackfill | None = associator.add_pose(pose_event(capture_id=5))

    assert backfill is not None
    assert backfill.depth.capture_id == 5
    assert backfill.pose.capture_id == 5
    assert associator.last_match is not None
    assert associator.last_match.depth is not None
    assert associator.last_match.depth.capture_id == 5
    assert associator.last_match.confidence is None

    associator.add_confidence(confidence_event(capture_id=5))
    assert associator.last_match.confidence is not None
    assert associator.last_match.confidence.capture_id == 5


def test_reordered_depth_confidence_and_pose_form_one_multimodal_capture() -> None:
    """Any arrival order preserves exact-key depth and optional confidence."""
    associator: FrameAssociator = FrameAssociator()
    associator.add_confidence(confidence_event(capture_id=9))
    associator.add_depth(depth_event(capture_id=9))
    associator.add_pose(pose_event(capture_id=9))

    assert associator.last_match is not None
    assert associator.last_match.pose is not None
    assert associator.last_match.depth is not None
    assert associator.last_match.confidence is not None


def test_late_depth_merges_into_existing_video_pose_match() -> None:
    """Depth arriving after RGB and pose remains part of the exact capture."""
    associator: FrameAssociator = FrameAssociator()
    associator.add_video(video_event(capture_id=11))
    associator.add_pose(pose_event(capture_id=11))
    associator.add_confidence(confidence_event(capture_id=11))

    associator.add_depth(depth_event(capture_id=11))

    assert associator.last_match is not None
    assert associator.last_match.video is not None
    assert associator.last_match.pose is not None
    assert associator.last_match.depth is not None
    assert associator.last_match.confidence is not None


def test_same_capture_confidence_with_wrong_dimensions_is_orphaned() -> None:
    """Capture identity alone cannot associate a different confidence grid."""
    associator: FrameAssociator = FrameAssociator()
    confidence: ConfidenceSampleEvent = replace(
        confidence_event(capture_id=12),
        width=2,
        row_stride_bytes=2,
        data=b"\x01\x02",
    )
    associator.add_confidence(confidence)
    associator.add_depth(depth_event(capture_id=12))
    associator.add_pose(pose_event(capture_id=12))

    assert associator.last_match is not None
    assert associator.last_match.depth is not None
    assert associator.last_match.confidence is None
    assert associator.orphan_confidence_count == 1
