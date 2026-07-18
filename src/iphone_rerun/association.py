"""Bounded accounting for independently transported video and ARKit pose."""

from _thread import LockType
from collections import OrderedDict
from dataclasses import dataclass, replace
from threading import Lock
from typing import TypeAlias

from iphone_rerun.samples import (
    ArkitPoseEvent,
    AssociatedFrame,
    ConfidenceSampleEvent,
    DepthSampleEvent,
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


@dataclass(frozen=True, slots=True)
class DepthBackfill:
    """One association newly completed by an arriving ARKit pose."""

    depth: DepthSampleEvent
    """Previously received depth image now carrying exact pose geometry."""
    pose: ArkitPoseEvent
    """Newly received exact-capture ARKit pose."""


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
        self._poses: OrderedDict[AssociationKey, ArkitPoseEvent] = OrderedDict()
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
        self.orphan_confidence_count: int = 0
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
            pose: ArkitPoseEvent | None = self._poses.pop(key, None)
            if pose is not None:
                self._record_match(video, pose)
                return
            self._videos[key] = video
            if len(self._videos) > self._max_pending:
                self._videos.popitem(last=False)
                self.evicted_video_count += 1

    def add_pose(self, pose: ArkitPoseEvent) -> DepthBackfill | None:
        """Account for a pose and return only a newly depth-completed association."""
        key: AssociationKey = self._key(pose)
        with self._lock:
            if key in self._seen_poses:
                self.duplicate_pose_count += 1
                return None
            self._remember(self._seen_poses, key)
            video: VideoSampleEvent | None = self._videos.pop(key, None)
            if video is not None:
                self._record_match(video, pose, key)
                matched: AssociatedFrame | None = self._associated.get(key)
                return DepthBackfill(matched.depth, pose) if matched is not None and matched.depth is not None else None
            existing: AssociatedFrame | None = self._associated.get(key)
            if existing is not None:
                updated: AssociatedFrame = replace(existing, pose=pose)
                self._record_associated(
                    key,
                    updated,
                )
                return DepthBackfill(updated.depth, pose) if updated.depth is not None else None
            self._poses[key] = pose
            depth: DepthSampleEvent | None = self._depths.pop(key, None)
            if depth is not None:
                confidence: ConfidenceSampleEvent | None = self._matching_confidence(
                    key, depth
                )
                associated: AssociatedFrame = AssociatedFrame(
                    None,
                    pose,
                    depth,
                    confidence,
                )
                self._record_associated(key, associated)
                return DepthBackfill(depth, pose)
            if len(self._poses) > self._max_pending:
                self._poses.popitem(last=False)
                self.evicted_pose_count += 1
            return None

    def add_depth(self, depth: DepthSampleEvent) -> AssociatedFrame | None:
        """Associate depth with an exact-key pose without waiting for RGB."""
        key: AssociationKey = self._key(depth)
        with self._lock:
            existing: AssociatedFrame | None = self._associated.get(key)
            pose: ArkitPoseEvent | None = self._poses.get(key)
            confidence: ConfidenceSampleEvent | None = self._matching_confidence(
                key, depth
            )
            if existing is not None or pose is not None or confidence is not None:
                associated: AssociatedFrame = (
                    replace(existing, depth=depth, confidence=confidence)
                    if existing is not None
                    else AssociatedFrame(None, pose, depth, confidence)
                )
                self._record_associated(key, associated)
                return associated
            self._depths[key] = depth
            if len(self._depths) > self._max_pending:
                self._depths.popitem(last=False)
            return None

    def add_confidence(self, confidence: ConfidenceSampleEvent) -> AssociatedFrame | None:
        """Attach confidence only to depth with the same node, epoch, and capture."""
        key: AssociationKey = self._key(confidence)
        with self._lock:
            associated: AssociatedFrame | None = self._associated.get(key)
            if associated is not None and associated.depth is not None:
                if not self._same_dimensions(associated.depth, confidence):
                    self.orphan_confidence_count += 1
                    return None
                updated: AssociatedFrame = replace(associated, confidence=confidence)
                self._record_associated(key, updated)
                return updated
            depth: DepthSampleEvent | None = self._depths.pop(key, None)
            if depth is not None:
                if not self._same_dimensions(depth, confidence):
                    self.orphan_confidence_count += 1
                    return None
                updated: AssociatedFrame = AssociatedFrame(
                    None, None, depth, confidence
                )
                self._record_associated(key, updated)
                return updated
            self._confidences[key] = confidence
            if len(self._confidences) > self._max_pending:
                self._confidences.popitem(last=False)
                self.orphan_confidence_count += 1
            return None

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
        pose: ArkitPoseEvent,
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
            self._matching_confidence(match_key, depth) if depth is not None else None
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

    def _matching_confidence(
        self,
        key: AssociationKey,
        depth: DepthSampleEvent,
    ) -> ConfidenceSampleEvent | None:
        """Pop matching confidence, counting a dimension mismatch as orphaned."""
        confidence: ConfidenceSampleEvent | None = self._confidences.pop(key, None)
        if confidence is None:
            return None
        if self._same_dimensions(depth, confidence):
            return confidence
        self.orphan_confidence_count += 1
        return None

    @staticmethod
    def _same_dimensions(
        depth: DepthSampleEvent,
        confidence: ConfidenceSampleEvent,
    ) -> bool:
        """Return whether depth and confidence describe the same pixel grid."""
        return depth.width == confidence.width and depth.height == confidence.height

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
        sample: VideoSampleEvent | ArkitPoseEvent | DepthSampleEvent | ConfidenceSampleEvent,
    ) -> AssociationKey:
        """Return the protocol's exclusive cross-stream association key."""
        return (sample.node_id, sample.stream_epoch, sample.capture_id)
