"""Kornia-rs AprilTag decoding with board-specific quality gates."""

from dataclasses import dataclass, field
from typing import Any

import kornia_rs as K
import numpy as np
from jaxtyping import Float, UInt8
from numpy import ndarray

from iphone_rerun.board import AprilTagBoardSpec, TagFamily


@dataclass(frozen=True, slots=True)
class CameraDetections:
    """Filtered AprilTag detections for one sampled camera frame."""

    label: str
    """Camera or node label that produced the frame."""
    tag_ids: list[int]
    """Accepted board tag identifiers."""
    corners_px: Float[ndarray, "n_tags 4 2"]
    """Corners in decoder order ``[TR, BR, BL, TL]``."""
    rejected_counts: dict[str, int] = field(default_factory=dict)
    """Rejected detection counts keyed by stable gate reason."""
    raw_count: int = 0
    """Number of raw decoder detections before gates."""


def make_decoder(family: TagFamily, width: int, height: int) -> Any:
    """Create one stateful kornia-rs decoder for an exact resolution."""
    if width <= 0 or height <= 0:
        raise ValueError("decoder dimensions must be positive")
    family_kind: Any = K.apriltag.family.TagFamilyKind(family)
    config: Any = K.apriltag.DecodeTagsConfig([family_kind])
    return K.apriltag.AprilTagDecoder(config, K.image.ImageSize(width, height))


@dataclass(slots=True)
class DecoderRegistry:
    """Own decoder instances keyed by node, family, and streamed resolution."""

    _decoders: dict[tuple[str, TagFamily, int, int], Any] = field(default_factory=dict)
    """Stateful decoder cache."""

    def get(self, node_id: str, family: TagFamily, width: int, height: int) -> Any:
        """Return the stable decoder instance for one node-resolution key."""
        key: tuple[str, TagFamily, int, int] = (node_id, family, width, height)
        decoder: Any | None = self._decoders.get(key)
        if decoder is None:
            decoder = make_decoder(family, width, height)
            self._decoders[key] = decoder
        return decoder

    def clear(self) -> None:
        """Discard every stateful decoder at a capture boundary."""
        self._decoders.clear()


def detect_tags(
    gray_hw: UInt8[ndarray, "height width"],
    decoder: Any,
    board: AprilTagBoardSpec,
    *,
    label: str = "",
    max_hamming: int = 1,
    min_decision_margin: float = 20.0,
) -> CameraDetections:
    """Decode a grayscale image and apply board, hamming, and margin gates."""
    if gray_hw.ndim != 2:
        raise ValueError("gray_hw must have shape (height, width)")
    if hasattr(decoder, "clear"):
        decoder.clear()
    gray_hw1: UInt8[ndarray, "height width 1"] = np.ascontiguousarray(gray_hw[..., None], dtype=np.uint8)
    raw_detections: Any = decoder.decode(gray_hw1)
    accepted_ids: list[int] = []
    accepted_corners: list[Float[ndarray, "4 2"]] = []
    rejected_counts: dict[str, int] = {}

    def reject(reason: str) -> None:
        rejected_counts[reason] = rejected_counts.get(reason, 0) + 1

    for detection in raw_detections:
        tag_id: int = int(detection.id)
        if tag_id not in board.tag_ids:
            reject("not_on_board")
            continue
        if int(detection.hamming) > max_hamming:
            reject("hamming")
            continue
        if float(detection.decision_margin) < min_decision_margin:
            reject("decision_margin")
            continue
        corners_px: Float[ndarray, "4 2"] = np.asarray(detection.quad.corners, dtype=np.float64)
        if corners_px.shape != (4, 2) or not np.isfinite(corners_px).all():
            reject("invalid_corners")
            continue
        accepted_ids.append(tag_id)
        accepted_corners.append(corners_px)

    stacked_corners_px: Float[ndarray, "n_tags 4 2"] = (
        np.stack(accepted_corners, axis=0)
        if accepted_corners
        else np.empty((0, 4, 2), dtype=np.float64)
    )
    return CameraDetections(
        label=label,
        tag_ids=accepted_ids,
        corners_px=stacked_corners_px,
        rejected_counts=rejected_counts,
        raw_count=len(raw_detections),
    )
