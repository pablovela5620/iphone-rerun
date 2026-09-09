"""Decode the clock's duplicated Gray-code bands from a camera frame.

Pass --corners as TL x y, TR x y, BR x y, BL x y for a TV seen in perspective.
Different top/bottom IDs expose a rolling-shutter transition; they are never
averaged. Frame IDs are display refresh counters, not millisecond timestamps.
"""

from dataclasses import dataclass
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageStat
import tyro


@dataclass(frozen=True, slots=True)
class Decode:
    """Read marker IDs from a captured clock image."""

    image: Path
    """Decoded camera frame or a screenshot of the clock."""
    corners: tuple[float, float, float, float, float, float, float, float] | None = None
    """Clock screen corners: top-left, top-right, bottom-right, bottom-left."""


def rectify(image: Image.Image, corners: tuple[float, ...] | None) -> Image.Image:
    """Map a selected planar screen to a fixed rectangle before sampling."""
    if corners is None:
        return image.convert("L").resize((1000, 500))
    equations: list[list[float]] = []
    values: list[float] = []
    targets: tuple[tuple[float, float], ...] = (
        (0.0, 0.0), (1000.0, 0.0), (1000.0, 500.0), (0.0, 500.0),
    )
    index: int
    x: float
    y: float
    for index, (x, y) in enumerate(targets):
        source_x: float = corners[index * 2]
        source_y: float = corners[index * 2 + 1]
        equations.extend((
            [x, y, 1.0, 0.0, 0.0, 0.0, -source_x * x, -source_x * y],
            [0.0, 0.0, 0.0, x, y, 1.0, -source_y * x, -source_y * y],
        ))
        values.extend((source_x, source_y))
    coefficients: list[float] = np.linalg.solve(
        np.array(equations, dtype=np.float64), np.array(values, dtype=np.float64)
    ).tolist()
    return image.convert("L").transform(
        (1000, 500), Image.Transform.PERSPECTIVE, coefficients,
        resample=Image.Resampling.BILINEAR,
    )


def decode_band(image: Image.Image, y: int) -> int:
    """Decode one 16-bit marker, rejecting low contrast or mixed bit samples."""
    def cell_value(cell: int) -> float:
        """Average a small patch well within one cell's edges."""
        patch: Image.Image = image.crop((cell * 50 + 20, y - 2, cell * 50 + 30, y + 3))
        return float(ImageStat.Stat(patch).mean[0])

    black: float = cell_value(1)
    white: float = cell_value(2)
    contrast: float = white - black
    if contrast < 40.0:
        raise ValueError("marker black/white reference contrast is too low")
    gray: int = 0
    cell: int
    for cell in range(3, 19):
        fraction: float = (cell_value(cell) - black) / contrast
        if 0.25 < fraction < 0.75:
            raise ValueError("marker contains an ambiguous bit; exposure overlaps a transition")
        gray = (gray << 1) | int(fraction >= 0.5)
    frame: int = gray
    shifted: int = gray >> 1
    while shifted:
        frame ^= shifted
        shifted >>= 1
    return frame


def main() -> None:
    """Print independently decoded top and bottom marker IDs as JSON."""
    arguments: Decode = tyro.cli(Decode)
    with Image.open(arguments.image) as source:
        image: Image.Image = rectify(source, arguments.corners)
    top: int = decode_band(image, 50)
    bottom: int = decode_band(image, 450)
    print(json.dumps({"top_frame": top, "bottom_frame": bottom, "same_frame": top == bottom}))


if __name__ == "__main__":
    main()
