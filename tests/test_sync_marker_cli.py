"""Exercise optical marker decoding through its command-line boundary."""

import json
from pathlib import Path
import subprocess
import sys

from PIL import Image, ImageDraw


def test_clock_marker_reports_two_different_display_frames(tmp_path: Path) -> None:
    """Rolling shutter evidence must remain visible instead of averaging IDs."""
    image: Image.Image = Image.new("RGB", (200, 100), "black")
    draw: ImageDraw.ImageDraw = ImageDraw.Draw(image)
    # Gray 0000_0000_0000_0111 represents frame 5; Gray 0011 is frame 2.
    draw.rectangle((20, 5, 29, 14), fill="white")
    draw.rectangle((160, 5, 189, 14), fill="white")
    draw.rectangle((20, 85, 29, 94), fill="white")
    draw.rectangle((170, 85, 189, 94), fill="white")
    image_path: Path = tmp_path / "clock.png"
    image.save(image_path)
    result: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, "scripts/decode_sync_marker.py", "--image", str(image_path)],
        check=True, text=True, capture_output=True,
    )
    decoded: dict[str, int | bool] = json.loads(result.stdout)
    assert decoded["top_frame"] == 5
    assert decoded["bottom_frame"] == 2
    assert decoded["same_frame"] is False
