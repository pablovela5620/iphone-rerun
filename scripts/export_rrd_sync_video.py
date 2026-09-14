"""Export two decoded RRD camera streams paired by their shared timeline.

This is source-video evidence, not a recording of the Rerun viewer. Camera
frames are selected by recorded timestamps, never by matching clock pixels.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
from PIL import Image, ImageDraw, ImageFont
import tyro

from iphone_rerun.sync_probe.capture_load import EncodedVideoSample, load_capture, select_stream


@dataclass(frozen=True, slots=True)
class Export:
    """Write an inspectable, bounded-memory camera comparison video."""

    recordings: list[Path]
    output: Path
    duration_seconds: float = 10.0
    start_seconds: float = 2.0
    timeline: str = "video"


def frames(events: list[EncodedVideoSample]) -> Iterator[av.VideoFrame]:
    """Decode sequentially, keeping source timestamps attached to pixels."""
    decoder: av.CodecContext = av.CodecContext.create("h264", "r")
    event: EncodedVideoSample
    for event in sorted(events, key=lambda value: value.timestamp_ns):
        packet: av.Packet = av.Packet(event.payload)
        packet.pts = event.timestamp_ns
        packet.dts = event.timestamp_ns
        packet.time_base = Fraction(1, 1_000_000_000)
        yield from decoder.decode(packet)
    yield from decoder.decode(None)


def main() -> None:
    """Pair nearest camera frames on the recorded shared video timeline."""
    arguments: Export = tyro.cli(Export)
    loaded: dict[str, dict[str, list[EncodedVideoSample]]] = load_capture(arguments.recordings, timeline=arguments.timeline)
    if len(loaded) != 2:
        raise ValueError("comparison export requires exactly two nodes")
    node_ids: list[str] = sorted(loaded)
    iterators: list[Iterator[av.VideoFrame]] = [frames(loaded[node][select_stream(loaded[node], None)]) for node in node_ids]
    previous: list[av.VideoFrame] = [next(iterator) for iterator in iterators]
    following: list[av.VideoFrame | None] = [next(iterator, None) for iterator in iterators]
    base: int = max(int(frame.pts) for frame in previous)
    start: int = base + round(arguments.start_seconds * 1e9)
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont = ImageFont.load_default(size=25)
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    output: av.container.OutputContainer = av.open(str(arguments.output), "w")
    stream: av.VideoStream = output.add_stream("libx264", rate=30)
    stream.width = 1920
    stream.height = 640
    stream.pix_fmt = "yuv420p"
    stream.options = {"crf": "18", "preset": "fast"}
    frame_index: int
    try:
        for frame_index in range(round(arguments.duration_seconds * 30)):
            target: int = start + round(frame_index * 1e9 / 30)
            canvas: Image.Image = Image.new("RGB", (1920, 640), (15, 18, 24))
            draw: ImageDraw.ImageDraw = ImageDraw.Draw(canvas)
            timestamps: list[int] = []
            index: int
            for index in range(2):
                while following[index] is not None and int(following[index].pts) <= target:
                    previous[index] = following[index]
                    following[index] = next(iterators[index], None)
                choices: list[av.VideoFrame] = [previous[index]]
                if following[index] is not None:
                    choices.append(following[index])
                chosen: av.VideoFrame = min(choices, key=lambda frame: abs(int(frame.pts) - target))
                if abs(int(chosen.pts) - target) > 50_000_000:
                    raise ValueError("recording ended or has a gap exceeding 50 ms")
                timestamps.append(int(chosen.pts))
                canvas.paste(chosen.to_image().resize((960, 540)), (index * 960, 50))
                draw.text((index * 960 + 20, 10), f"Camera {index + 1}  {node_ids[index][:8]}", font=font, fill="white")
            draw.text((20, 602), f"Shared timeline +{(target-base)/1e9:06.3f}s | selected frame timestamps differ {abs(timestamps[0]-timestamps[1])/1e6:.2f} ms", font=font, fill="white")
            frame: av.VideoFrame = av.VideoFrame.from_ndarray(np.asarray(canvas), format="rgb24")
            frame.pts = frame_index
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode(None):
            output.mux(packet)
    finally:
        output.close()
    print(arguments.output)


if __name__ == "__main__":
    main()
