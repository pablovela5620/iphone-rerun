"""Pure geometry for the printed AprilTag alignment board."""

from dataclasses import asdict, dataclass, replace
from functools import cache
import hashlib
import json
from typing import Literal, NamedTuple, TypeAlias

import numpy as np
from jaxtyping import Float
from numpy import ndarray

TagFamily: TypeAlias = Literal["tag16_h5", "tag25_h9", "tag36_h10", "tag36_h11"]
TagRotationDeg: TypeAlias = Literal[0, 90, 180, 270]


class TagCenterM(NamedTuple):
    """Board-frame tag center in metres, with X right and Y up."""

    x_m: float
    y_m: float


_MAKERWORLD_IDS_GRID: tuple[tuple[int, ...], ...] = tuple(
    tuple((5 - row) * 6 + (5 - col) for col in range(6)) for row in range(6)
)


@dataclass(frozen=True, slots=True)
class AprilTagBoardSpec:
    """Planar AprilTag board whose board frame is the physical plate center."""

    family: TagFamily = "tag36_h11"
    """Decoder family used by every tag."""
    rows: int = 6
    """Number of rows, counted from board +Y toward -Y."""
    cols: int = 6
    """Number of columns, counted from board -X toward +X."""
    tag_size_m: float = 0.016
    """Black-square tag edge length in metres at the model's base scale."""
    pitch_m: float = 0.020
    """Center-to-center tag pitch in metres at the model's base scale."""
    plate_size_m: tuple[float, float] = (0.120, 0.120)
    """Physical plate width and height in metres."""
    ids_grid: tuple[tuple[int, ...], ...] = _MAKERWORLD_IDS_GRID
    """Tag identifiers arranged by board row and column."""
    tag_rotation_deg: TagRotationDeg = 0
    """Resolved in-plane print rotation used to order object corners."""

    def __post_init__(self) -> None:
        """Validate physical dimensions and the ID grid."""
        if self.rows <= 0 or self.cols <= 0:
            raise ValueError("rows and cols must be positive")
        if self.tag_size_m <= 0.0 or self.pitch_m <= 0.0 or any(size <= 0.0 for size in self.plate_size_m):
            raise ValueError("board dimensions must be positive")
        if self.tag_rotation_deg not in (0, 90, 180, 270):
            raise ValueError("tag_rotation_deg must be one of 0, 90, 180, 270")
        if len(self.ids_grid) != self.rows:
            raise ValueError(f"ids_grid rows must match rows={self.rows}")
        tag_ids: list[int] = []
        for row_ids in self.ids_grid:
            if len(row_ids) != self.cols:
                raise ValueError(f"each ids_grid row must have cols={self.cols} entries")
            tag_ids.extend(row_ids)
        if len(set(tag_ids)) != len(tag_ids):
            raise ValueError("tag IDs must be unique")

    @classmethod
    def makerworld_6x6(cls) -> "AprilTagBoardSpec":
        """Return the unscaled MakerWorld board; print rotation starts unresolved at zero."""
        return cls()

    @classmethod
    def single_tag(
        cls,
        tag_id: int,
        tag_size_m: float,
        *,
        tag_rotation_deg: TagRotationDeg = 0,
    ) -> "AprilTagBoardSpec":
        """Return one tag centered on the board origin."""
        return cls(
            rows=1,
            cols=1,
            tag_size_m=tag_size_m,
            pitch_m=tag_size_m,
            plate_size_m=(tag_size_m, tag_size_m),
            ids_grid=((tag_id,),),
            tag_rotation_deg=tag_rotation_deg,
        )

    def scaled(self, factor: float) -> "AprilTagBoardSpec":
        """Return a copy with every physical dimension uniformly scaled."""
        if factor <= 0.0:
            raise ValueError("scale factor must be positive")
        return replace(
            self,
            tag_size_m=self.tag_size_m * factor,
            pitch_m=self.pitch_m * factor,
            plate_size_m=(self.plate_size_m[0] * factor, self.plate_size_m[1] * factor),
        )

    @property
    def tag_ids(self) -> set[int]:
        """Return all tag identifiers printed on the board."""
        return {tag_id for row_ids in self.ids_grid for tag_id in row_ids}

    def tag_center_m(self, tag_id: int) -> TagCenterM:
        """Return one tag center in board coordinates."""
        for row, row_ids in enumerate(self.ids_grid):
            for col, candidate_id in enumerate(row_ids):
                if candidate_id == tag_id:
                    x_m: float = (float(col) - (float(self.cols) - 1.0) / 2.0) * self.pitch_m
                    y_m: float = ((float(self.rows) - 1.0) / 2.0 - float(row)) * self.pitch_m
                    return TagCenterM(x_m=x_m, y_m=y_m)
        raise ValueError(f"tag_id {tag_id} is not present on this board")

    def tag_corners_board(self, tag_id: int) -> Float[ndarray, "4 3"]:
        """Return black-square corners in decoder order ``[TR, BR, BL, TL]``."""
        corners_m: Float[ndarray, "4 3"] | None = _object_points_by_tag(self).get(tag_id)
        if corners_m is None:
            raise ValueError(f"tag_id {tag_id} is not present on this board")
        return corners_m

    def tag_outline(self, tag_id: int) -> Float[ndarray, "5 3"]:
        """Return a closed tag outline in board coordinates."""
        corners_m: Float[ndarray, "4 3"] = self.tag_corners_board(tag_id)
        return np.vstack([corners_m, corners_m[:1]])

    def board_outline(self) -> Float[ndarray, "5 3"]:
        """Return the closed physical plate perimeter in board coordinates."""
        half_width_m: float = self.plate_size_m[0] / 2.0
        half_height_m: float = self.plate_size_m[1] / 2.0
        return np.asarray(
            [
                [half_width_m, half_height_m, 0.0],
                [half_width_m, -half_height_m, 0.0],
                [-half_width_m, -half_height_m, 0.0],
                [-half_width_m, half_height_m, 0.0],
                [half_width_m, half_height_m, 0.0],
            ],
            dtype=np.float64,
        )

    def board_hash(self, *, rotation_resolved: bool = True) -> str:
        """Return a stable SHA-256 key including resolved or unresolved rotation."""
        values: dict[str, object] = asdict(self)
        if not rotation_resolved:
            values["tag_rotation_deg"] = None
        payload: str = json.dumps(values, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@cache
def _object_points_by_tag(
    board: AprilTagBoardSpec,
) -> dict[int, Float[ndarray, "4 3"]]:
    """Build immutable tag-corner arrays once per complete frozen board spec."""
    corners_by_tag: dict[int, Float[ndarray, "4 3"]] = {}
    half_size_m: float = board.tag_size_m / 2.0
    for row, row_ids in enumerate(board.ids_grid):
        for col, tag_id in enumerate(row_ids):
            x_m: float = (float(col) - (float(board.cols) - 1.0) / 2.0) * board.pitch_m
            y_m: float = ((float(board.rows) - 1.0) / 2.0 - float(row)) * board.pitch_m
            upright_corners_m: Float[ndarray, "4 3"] = np.asarray(
                [
                    [x_m + half_size_m, y_m + half_size_m, 0.0],
                    [x_m + half_size_m, y_m - half_size_m, 0.0],
                    [x_m - half_size_m, y_m - half_size_m, 0.0],
                    [x_m - half_size_m, y_m + half_size_m, 0.0],
                ],
                dtype=np.float64,
            )
            corners_m: Float[ndarray, "4 3"] = np.roll(
                upright_corners_m,
                board.tag_rotation_deg // 90,
                axis=0,
            )
            corners_m.flags.writeable = False
            corners_by_tag[tag_id] = corners_m
    return corners_by_tag
