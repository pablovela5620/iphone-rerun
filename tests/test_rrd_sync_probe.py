"""Exercise synchronization analysis using real saved RRD video."""

from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import rerun as rr
from PIL import Image, ImageDraw

from iphone_rerun.sync_probe import analyze_capture


def test_two_rrd_camera_streams_retain_known_eight_millisecond_offset(tmp_path: Path) -> None:
    """The offline RRD path must compare pixels on the recorded shared timeline."""
    path: Path = tmp_path / "flash.rrd"
    recording: rr.RecordingStream = rr.RecordingStream("sync-test")
    recording.save(path)
    encoder: av.VideoCodecContext = av.CodecContext.create("libx264", "w")
    encoder.width = 96
    encoder.height = 64
    encoder.pix_fmt = "yuv420p"
    encoder.time_base = Fraction(1, 30)
    encoder.options = {"preset": "ultrafast", "tune": "zerolatency", "g": "30", "bf": "0"}
    frame_index: int
    for frame_index in range(300):
        bright: bool = frame_index >= 30 and (frame_index - 30) % 60 < 8
        image: Image.Image = Image.new("RGB", (96, 64), (16, 16, 16))
        ImageDraw.Draw(image).rectangle((0, 0, 23, 15), fill=(235, 235, 235) if bright else (16, 16, 16))
        frame: av.VideoFrame = av.VideoFrame.from_ndarray(np.asarray(image), format="rgb24")
        frame.pts = frame_index
        packet: av.Packet
        for packet in encoder.encode(frame):
            node: str
            offset: float
            for node, offset in (("a", 0.0), ("b", 0.008)):
                recording.set_time("video", duration=frame_index / 30.0 + offset)
                recording.log(f"/{node}/world/camera/image", rr.VideoStream(
                    codec=rr.VideoCodec.H264, sample=bytes(packet), is_keyframe=packet.is_keyframe,
                ))
    recording.flush()
    recording.disconnect()
    result = analyze_capture([path], regions_by_node={"a": (0.0, 0.0, 0.25, 0.25), "b": (0.0, 0.0, 0.25, 0.25)})
    assert set(result.nodes) == {"a", "b"}
    assert result.nodes["a"].frame_count == 300
    assert result.comparison.max_delta_ns == 8_000_000
    assert len(result.comparison.flashes) == 5
