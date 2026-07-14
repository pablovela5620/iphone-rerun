"""Bounded accounting for independently transported video and ARKit pose."""

from _thread import LockType
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import TypeAlias

from iphone_rerun.samples import (
    AssociatedFrame,
    ConfidenceSampleEvent,
    DepthSampleEvent,
    PoseSampleEvent,
    VideoSampleEvent,
)

AssociationKey: TypeAlias = tuple[str, int, int]


@dataclass(frozen=True, slots=True)
class AssociationStats:
    """Detached capture-association verification counters."""

    matches: int
    """Exact video/pose capture-key matches."""
    video_orphans: int
    """Currently pending video samples without a pose."""
    pose_orphans: int
    """Currently pending pose samples without video."""
    video_evictions: int
    """Video orphans evicted from bounded accounting."""
    pose_evictions: int
    """Pose orphans evicted from bounded accounting."""


class FrameAssociator:
    """Verify capture identities without gating either ingest stream."""

    def __init__(self, max_pending: int = 90) -> None:
        """Create empty, bounded association accounting.

        Args:
            max_pending: Maximum unmatched samples retained on each side.
        """
        if max_pending <= 0:
            raise ValueError("max_pending must be positive")
        self._lock: LockType = Lock()
        self._max_pending: int = max_pending
        self._videos: OrderedDict[AssociationKey, VideoSampleEvent] = OrderedDict()
        self._poses: OrderedDict[AssociationKey, PoseSampleEvent] = OrderedDict()
        self._seen_videos: OrderedDict[AssociationKey, None] = OrderedDict()
        self._seen_poses: OrderedDict[AssociationKey, None] = OrderedDict()
        self._depths: OrderedDict[AssociationKey, DepthSampleEvent] = OrderedDict()
        self._confidences: OrderedDict[AssociationKey, ConfidenceSampleEvent] = OrderedDict()
        self._associated: OrderedDict[AssociationKey, AssociatedFrame] = OrderedDict()
        self.matched_count: int = 0
        self.evicted_video_count: int = 0
        self.evicted_pose_count: int = 0
        self.duplicate_video_count: int = 0
        self.duplicate_pose_count: int = 0
        self.last_match: AssociatedFrame | None = None

    @property
    def orphan_video_count(self) -> int:
        """Return the number of currently unmatched video samples."""
        with self._lock:
            return len(self._videos)

    @property
    def orphan_pose_count(self) -> int:
        """Return the number of currently unmatched pose samples."""
        with self._lock:
            return len(self._poses)

    def add_video(self, video: VideoSampleEvent) -> None:
        """Account for one video sample without delaying its consumer."""
        key: AssociationKey = self._key(video)
        with self._lock:
            if key in self._seen_videos:
                self.duplicate_video_count += 1
                return
            self._remember(self._seen_videos, key)
            pose: PoseSampleEvent | None = self._poses.pop(key, None)
            if pose is not None:
                self._record_match(video, pose)
                return
            self._videos[key] = video
            if len(self._videos) > self._max_pending:
                self._videos.popitem(last=False)
                self.evicted_video_count += 1

    def add_pose(self, pose: PoseSampleEvent) -> None:
        """Account for one pose sample without delaying its consumer."""
        key: AssociationKey = self._key(pose)
        with self._lock:
            if key in self._seen_poses:
                self.duplicate_pose_count += 1
                return
            self._remember(self._seen_poses, key)
            video: VideoSampleEvent | None = self._videos.pop(key, None)
            if video is not None:
                self._record_match(video, pose, key)
                return
            self._poses[key] = pose
            depth: DepthSampleEvent | None = self._depths.pop(key, None)
            if depth is not None:
                confidence: ConfidenceSampleEvent | None = self._confidences.pop(key, None)
                self._record_associated(key, AssociatedFrame(None, pose, depth, confidence))
            if len(self._poses) > self._max_pending:
                self._poses.popitem(last=False)
                self.evicted_pose_count += 1

    def add_depth(self, depth: DepthSampleEvent) -> None:
        """Associate depth with an exact-key pose without waiting for RGB."""
        key: AssociationKey = self._key(depth)
        with self._lock:
            pose: PoseSampleEvent | None = self._poses.get(key)
            if pose is not None:
                confidence: ConfidenceSampleEvent | None = self._confidences.pop(key, None)
                self._record_associated(key, AssociatedFrame(None, pose, depth, confidence))
                return
            self._depths[key] = depth
            if len(self._depths) > self._max_pending:
                self._depths.popitem(last=False)

    def add_confidence(self, confidence: ConfidenceSampleEvent) -> None:
        """Attach confidence only to depth with the same node, epoch, and capture."""
        key: AssociationKey = self._key(confidence)
        with self._lock:
            associated: AssociatedFrame | None = self._associated.get(key)
            if associated is not None and associated.depth is not None:
                updated: AssociatedFrame = AssociatedFrame(
                    associated.video,
                    associated.pose,
                    associated.depth,
                    confidence,
                )
                self._record_associated(key, updated)
                return
            self._confidences[key] = confidence
            if len(self._confidences) > self._max_pending:
                self._confidences.popitem(last=False)

    def snapshot(self) -> AssociationStats:
        """Return one internally consistent accounting snapshot."""
        with self._lock:
            return AssociationStats(
                matches=self.matched_count,
                video_orphans=len(self._videos),
                pose_orphans=len(self._poses),
                video_evictions=self.evicted_video_count,
                pose_evictions=self.evicted_pose_count,
            )

    def _record_match(
        self,
        video: VideoSampleEvent,
        pose: PoseSampleEvent,
        key: AssociationKey | None = None,
    ) -> None:
        """Record one exact-key match while holding the accounting lock."""
        self.matched_count += 1
        match_key: AssociationKey = self._key(video) if key is None else key
        existing: AssociatedFrame | None = self._associated.get(match_key)
        depth: DepthSampleEvent | None = self._depths.pop(match_key, None)
        if depth is None and existing is not None:
            depth = existing.depth
        confidence: ConfidenceSampleEvent | None = (
            self._confidences.pop(match_key, None) if depth is not None else None
        )
        if confidence is None and existing is not None:
            confidence = existing.confidence
        self._record_associated(
            match_key,
            AssociatedFrame(video, pose, depth, confidence),
        )

    def _record_associated(self, key: AssociationKey, frame: AssociatedFrame) -> None:
        """Remember the latest exact-key multimodal association."""
        self._associated[key] = frame
        self.last_match = frame
        if len(self._associated) > self._max_pending * 2:
            self._associated.popitem(last=False)

    def _remember(
        self,
        seen: OrderedDict[AssociationKey, None],
        key: AssociationKey,
    ) -> None:
        """Retain a bounded duplicate tombstone set while holding the lock."""
        seen[key] = None
        if len(seen) > self._max_pending * 2:
            seen.popitem(last=False)

    @staticmethod
    def _key(
        sample: VideoSampleEvent | PoseSampleEvent | DepthSampleEvent | ConfidenceSampleEvent,
    ) -> AssociationKey:
        """Return the protocol's exclusive cross-stream association key."""
        return (sample.node_id, sample.stream_epoch, sample.capture_id)
