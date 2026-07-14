"""Bounded association of independently transported video and ARKit pose."""

from collections import OrderedDict
from collections.abc import Callable
from typing import TypeAlias

from iphone_rerun.samples import AssociatedFrame, PoseSampleEvent, VideoSampleEvent

AssociationKey: TypeAlias = tuple[str, int, int]


class FrameAssociator:
    """Match samples exclusively by node, stream epoch, and capture id."""

    def __init__(
        self,
        on_frame: Callable[[AssociatedFrame], None],
        max_pending: int = 90,
    ) -> None:
        """Create an empty associator.

        Args:
            on_frame: Synchronous consumer for completed or unpaired captures.
            max_pending: Maximum independently pending samples on each side.
        """
        self._on_frame: Callable[[AssociatedFrame], None] = on_frame
        self._max_pending: int = max_pending
        self._videos: OrderedDict[AssociationKey, VideoSampleEvent] = OrderedDict()
        self._poses: OrderedDict[AssociationKey, PoseSampleEvent] = OrderedDict()
        self.evicted_video_count: int = 0
        self.evicted_pose_count: int = 0

    def add_video(self, video: VideoSampleEvent, *, expects_pose: bool) -> None:
        """Accept one video sample and emit it immediately when unposed.

        Args:
            video: Encoded sample to associate.
            expects_pose: Whether this node is currently in ARKit capture mode.
        """
        if not expects_pose:
            self._on_frame(AssociatedFrame(video=video, pose=None))
            return
        key: AssociationKey = self._key(video)
        pose: PoseSampleEvent | None = self._poses.pop(key, None)
        if pose is not None:
            self._on_frame(AssociatedFrame(video=video, pose=pose))
            return
        self._videos[key] = video
        if len(self._videos) > self._max_pending:
            _oldest_key: AssociationKey
            oldest_video: VideoSampleEvent
            _oldest_key, oldest_video = self._videos.popitem(last=False)
            self.evicted_video_count += 1
            self._on_frame(AssociatedFrame(video=oldest_video, pose=None))

    def add_pose(self, pose: PoseSampleEvent) -> None:
        """Accept one pose sample and emit it when matching video is pending.

        Args:
            pose: ARKit pose and intrinsics sample to associate.
        """
        key: AssociationKey = self._key(pose)
        video: VideoSampleEvent | None = self._videos.pop(key, None)
        if video is not None:
            self._on_frame(AssociatedFrame(video=video, pose=pose))
            return
        self._poses[key] = pose
        if len(self._poses) > self._max_pending:
            _oldest_key: AssociationKey
            oldest_pose: PoseSampleEvent
            _oldest_key, oldest_pose = self._poses.popitem(last=False)
            self.evicted_pose_count += 1
            self._on_frame(AssociatedFrame(video=None, pose=oldest_pose))

    @staticmethod
    def _key(sample: VideoSampleEvent | PoseSampleEvent) -> AssociationKey:
        """Return the protocol's exclusive cross-stream association key."""
        return (sample.node_id, sample.stream_epoch, sample.capture_id)
