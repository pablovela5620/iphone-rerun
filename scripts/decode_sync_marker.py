"""Decode duplicated 16-bit Gray-code marker bands from a camera frame."""

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import tyro
from PIL import Image, ImageStat


@dataclass(frozen=True, slots=True)
class Decode:
    image: Path
    corners: tuple[float, float, float, float, float, float, float, float] | None = None


def rectify(image: Image.Image, corners: tuple[float, ...] | None) -> Image.Image:
    gray: Image.Image = image.convert("L")
    if corners is None:
        return gray.resize((1000, 500))
    eqs, vals = [], []
    for i, (x, y) in enumerate(((0.0, 0.0), (1000.0, 0.0), (1000.0, 500.0), (0.0, 500.0))):
        sx, sy = corners[i * 2], corners[i * 2 + 1]
        eqs.extend(([x, y, 1.0, 0.0, 0.0, 0.0, -sx * x, -sx * y], [0.0, 0.0, 0.0, x, y, 1.0, -sy * x, -sy * y]))
        vals.extend((sx, sy))
    coeffs: list[float] = np.linalg.solve(np.array(eqs, dtype=np.float64), np.array(vals, dtype=np.float64)).tolist()
    return gray.transform((1000, 500), Image.Transform.PERSPECTIVE, coeffs, resample=Image.Resampling.BILINEAR)


def decode_band(image: Image.Image, y: int) -> int:
    def cell(c: int) -> float:
        return float(ImageStat.Stat(image.crop((c * 50 + 20, y - 2, c * 50 + 30, y + 3))).mean[0])

    black, white = cell(1), cell(2)
    contrast: float = white - black
    if contrast < 40.0:
        raise ValueError("marker black/white reference contrast is too low")
    gray: int = 0
    for c in range(3, 19):
        f: float = (cell(c) - black) / contrast
        if 0.25 < f < 0.75:
            raise ValueError("marker contains an ambiguous bit; exposure overlaps a transition")
        gray = (gray << 1) | int(f >= 0.5)
    frame, shifted = gray, gray >> 1
    while shifted:
        frame ^= shifted
        shifted >>= 1
    return frame


def main() -> None:
    args: Decode = tyro.cli(Decode)
    with Image.open(args.image) as src:
        img: Image.Image = rectify(src, args.corners)
    top, bottom = decode_band(img, 50), decode_band(img, 450)
    print(json.dumps({"top_frame": top, "bottom_frame": bottom, "same_frame": top == bottom}))


if __name__ == "__main__":
    main()
