"""Export two decoded RRD camera streams paired by their shared timeline."""

from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import tyro
from PIL import Image, ImageDraw, ImageFont

from iphone_rerun.sync_probe.capture_load import EncodedVideoSample, load_capture, select_stream


@dataclass(frozen=True, slots=True)
class Export:
    recordings: list[Path]
    output: Path
    duration_seconds: float = 10.0
    start_seconds: float = 2.0
    timeline: str = "video"


def _frames(events: list[EncodedVideoSample]) -> Iterator[av.VideoFrame]:
    dec: av.CodecContext = av.CodecContext.create("h264", "r")
    for ev in sorted(events, key=lambda v: v.timestamp_ns):
        pkt: av.Packet = av.Packet(ev.payload)
        pkt.pts = pkt.dts = ev.timestamp_ns
        pkt.time_base = Fraction(1, 1_000_000_000)
        yield from dec.decode(pkt)
    yield from dec.decode(None)


def main() -> None:
    args: Export = tyro.cli(Export)
    loaded: dict[str, dict[str, list[EncodedVideoSample]]] = load_capture(args.recordings, timeline=args.timeline)
    if len(loaded) != 2:
        raise ValueError("comparison export requires exactly two nodes")
    nids: list[str] = sorted(loaded)
    iters: list[Iterator[av.VideoFrame]] = [_frames(loaded[n][select_stream(loaded[n], None)]) for n in nids]
    prev: list[av.VideoFrame] = [next(it) for it in iters]
    nxt: list[av.VideoFrame | None] = [next(it, None) for it in iters]
    base: int = max(int(f.pts) for f in prev)
    start: int = base + round(args.start_seconds * 1e9)
    font = ImageFont.load_default(size=25)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    out: av.container.OutputContainer = av.open(str(args.output), "w")
    stream: av.VideoStream = out.add_stream("libx264", rate=30)
    stream.width, stream.height, stream.pix_fmt, stream.options = 1920, 640, "yuv420p", {"crf": "18", "preset": "fast"}
    try:
        for fi in range(round(args.duration_seconds * 30)):
            target: int = start + round(fi * 1e9 / 30)
            canvas: Image.Image = Image.new("RGB", (1920, 640), (15, 18, 24))
            draw: ImageDraw.ImageDraw = ImageDraw.Draw(canvas)
            ts: list[int] = []
            for i in range(2):
                while nxt[i] is not None and int(nxt[i].pts) <= target:
                    prev[i], nxt[i] = nxt[i], next(iters[i], None)
                chosen: av.VideoFrame = min([f for f in (prev[i], nxt[i]) if f is not None], key=lambda f: abs(int(f.pts) - target))
                if abs(int(chosen.pts) - target) > 50_000_000:
                    raise ValueError("recording ended or has a gap exceeding 50 ms")
                ts.append(int(chosen.pts))
                canvas.paste(chosen.to_image().resize((960, 540)), (i * 960, 50))
                draw.text((i * 960 + 20, 10), f"Camera {i + 1}  {nids[i][:8]}", font=font, fill="white")
            draw.text((20, 602), f"Shared timeline +{(target - base) / 1e9:06.3f}s | diff {abs(ts[0] - ts[1]) / 1e6:.2f} ms", font=font, fill="white")
            vf: av.VideoFrame = av.VideoFrame.from_ndarray(np.asarray(canvas), format="rgb24")
            vf.pts = fi
            for pkt in stream.encode(vf):
                out.mux(pkt)
        for pkt in stream.encode(None):
            out.mux(pkt)
    finally:
        out.close()
    print(args.output)


if __name__ == "__main__":
    main()
