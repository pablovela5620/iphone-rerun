"""Command-line TCP sender for the synthetic H.264 source."""

import socket
import time
from typing import Final

import tyro

from iphone_rerun.protocol import DEFAULT_INGEST_PORT, encode_hello, encode_video_sample
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples

DEVICE_ID: Final[str] = "synthetic-cam"


def main(
    host: str = "127.0.0.1",
    port: int = DEFAULT_INGEST_PORT,
    loop_count: int = 1,
    fps: int = 30,
) -> None:
    """Generate and send paced synthetic H.264 samples.

    Args:
        host: Ingest server host.
        port: Ingest server TCP port.
        loop_count: Number of times to repeat the generated sequence.
        fps: Generated and transmitted frames per second.

    Raises:
        ValueError: If loop_count is not positive.
    """
    if loop_count <= 0:
        raise ValueError("loop_count must be positive")
    samples: list[SyntheticSample] = generate_h264_samples(fps=fps)
    loop_duration_ns: int = round(len(samples) * 1_000_000_000 / fps)
    total_samples: int = len(samples) * loop_count
    print(f"Connecting to {host}:{port}")
    client_socket: socket.socket = socket.create_connection((host, port))
    with client_socket:
        hello_bytes: bytes = encode_hello(
            device_id=DEVICE_ID,
            model="synthetic",
            camera="pattern",
        )
        client_socket.sendall(hello_bytes)
        started_at: float = time.monotonic()
        sent_count: int = 0
        loop_index: int
        for loop_index in range(loop_count):
            pts_offset_ns: int = loop_index * loop_duration_ns
            sample: SyntheticSample
            for sample in samples:
                target_time: float = started_at + sent_count / fps
                remaining_seconds: float = target_time - time.monotonic()
                if remaining_seconds > 0.0:
                    time.sleep(remaining_seconds)
                wire_bytes: bytes = encode_video_sample(
                    device_id=DEVICE_ID,
                    pts_ns=sample.pts_ns + pts_offset_ns,
                    keyframe=sample.keyframe,
                    payload=sample.data,
                )
                client_socket.sendall(wire_bytes)
                sent_count += 1
                if sent_count == 1 or sent_count % fps == 0 or sent_count == total_samples:
                    print(f"Sent {sent_count}/{total_samples} samples")
    print("Synthetic stream complete")


if __name__ == "__main__":
    tyro.cli(main)
