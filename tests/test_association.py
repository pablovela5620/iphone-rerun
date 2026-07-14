"""Behavioral tests for capture-id video/pose association."""

from iphone_rerun.association import FrameAssociator
from iphone_rerun.samples import AssociatedFrame, PoseSampleEvent, VideoSampleEvent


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


def test_same_capture_associates_after_video_pose_delay() -> None:
    """Only the exact delayed pose completes a pending video capture."""
    emitted: list[AssociatedFrame] = []
    associator: FrameAssociator = FrameAssociator(on_frame=emitted.append)
    video: VideoSampleEvent = video_event(capture_id=7)
    pose: PoseSampleEvent = pose_event(capture_id=7)

    associator.add_video(video, expects_pose=True)
    assert emitted == []
    associator.add_pose(pose)

    assert emitted == [AssociatedFrame(video=video, pose=pose)]


def test_pose_before_video_associates_after_reordering() -> None:
    """Transport reordering does not change capture-id association."""
    emitted: list[AssociatedFrame] = []
    associator: FrameAssociator = FrameAssociator(on_frame=emitted.append)
    video: VideoSampleEvent = video_event(capture_id=8)
    pose: PoseSampleEvent = pose_event(capture_id=8)

    associator.add_pose(pose)
    assert emitted == []
    associator.add_video(video, expects_pose=True)

    assert emitted == [AssociatedFrame(video=video, pose=pose)]


def test_pose_without_video_is_emitted_when_pending_capacity_evicts_it() -> None:
    """A dropped RGB side cannot stop pose-only trajectory advancement."""
    emitted: list[AssociatedFrame] = []
    associator: FrameAssociator = FrameAssociator(
        on_frame=emitted.append,
        max_pending=2,
    )
    oldest: PoseSampleEvent = pose_event(capture_id=1)

    associator.add_pose(oldest)
    associator.add_pose(pose_event(capture_id=2))
    associator.add_pose(pose_event(capture_id=3))

    assert emitted == [AssociatedFrame(video=None, pose=oldest)]
    assert associator.evicted_pose_count == 1


def test_video_without_pose_is_emitted_when_pending_capacity_evicts_it() -> None:
    """A dropped pose side eventually logs its RGB sample alone."""
    emitted: list[AssociatedFrame] = []
    associator: FrameAssociator = FrameAssociator(
        on_frame=emitted.append,
        max_pending=2,
    )
    oldest: VideoSampleEvent = video_event(capture_id=1)

    associator.add_video(oldest, expects_pose=True)
    associator.add_video(video_event(capture_id=2), expects_pose=True)
    associator.add_video(video_event(capture_id=3), expects_pose=True)

    assert emitted == [AssociatedFrame(video=oldest, pose=None)]
    assert associator.evicted_video_count == 1


def test_equal_capture_ids_from_different_epochs_never_associate() -> None:
    """ARKit world resets remain isolated even when capture ids repeat."""
    emitted: list[AssociatedFrame] = []
    associator: FrameAssociator = FrameAssociator(
        on_frame=emitted.append,
        max_pending=1,
    )
    epoch_one_video: VideoSampleEvent = video_event(epoch=1, capture_id=9)
    epoch_two_pose: PoseSampleEvent = pose_event(epoch=2, capture_id=9)

    associator.add_video(epoch_one_video, expects_pose=True)
    associator.add_pose(epoch_two_pose)
    associator.add_video(video_event(epoch=3, capture_id=10), expects_pose=True)
    associator.add_pose(pose_event(epoch=3, capture_id=11))

    assert AssociatedFrame(video=epoch_one_video, pose=None) in emitted
    assert AssociatedFrame(video=None, pose=epoch_two_pose) in emitted
    assert all(frame.video is None or frame.pose is None for frame in emitted[:2])


def test_equal_capture_ids_from_different_nodes_never_associate() -> None:
    """Node-local world frames and captures stay isolated."""
    emitted: list[AssociatedFrame] = []
    associator: FrameAssociator = FrameAssociator(
        on_frame=emitted.append,
        max_pending=1,
    )
    first_video: VideoSampleEvent = video_event(node_id="phone-1", capture_id=4)
    second_pose: PoseSampleEvent = pose_event(node_id="phone-2", capture_id=4)

    associator.add_video(first_video, expects_pose=True)
    associator.add_pose(second_pose)
    associator.add_video(
        video_event(node_id="phone-3", capture_id=5),
        expects_pose=True,
    )
    associator.add_pose(pose_event(node_id="phone-3", capture_id=6))

    assert AssociatedFrame(video=first_video, pose=None) in emitted
    assert AssociatedFrame(video=None, pose=second_pose) in emitted


def test_video_from_non_arkit_mode_passes_through_immediately() -> None:
    """Ultrawide capture does not wait for pose association."""
    emitted: list[AssociatedFrame] = []
    associator: FrameAssociator = FrameAssociator(on_frame=emitted.append)
    video: VideoSampleEvent = video_event()

    associator.add_video(video, expects_pose=False)

    assert emitted == [AssociatedFrame(video=video, pose=None)]
