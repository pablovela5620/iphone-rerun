"""Command-line TCP sender for the synthetic H.264 source."""

import socket
import sys
import time

from iphone_rerun.protocol import encode_hello, encode_video_sample
from iphone_rerun.synthetic import SyntheticSample, generate_h264_samples


def main(
    host: str = "127.0.0.1",
    port: int = 9911,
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
            device_id="synthetic-cam",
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
                    device_id="synthetic-cam",
                    pts_ns=sample.pts_ns + pts_offset_ns,
                    keyframe=sample.keyframe,
                    payload=sample.data,
                )
                client_socket.sendall(wire_bytes)
                sent_count += 1
                if sent_count == 1 or sent_count % fps == 0 or sent_count == total_samples:
                    print(f"Sent {sent_count}/{total_samples} samples")
    print("Synthetic stream complete")


def _fallback_cli(arguments: list[str]) -> None:
    """Run the CLI without tyro using simple named arguments.

    Args:
        arguments: Command-line arguments excluding the executable name.
    """
    values: dict[str, str] = {}
    index: int = 0
    while index < len(arguments):
        name: str = arguments[index]
        if not name.startswith("--") or index + 1 >= len(arguments):
            raise SystemExit(
                "usage: synthetic_client [--host HOST] [--port PORT] "
                "[--loop-count COUNT] [--fps FPS]"
            )
        values[name[2:].replace("-", "_")] = arguments[index + 1]
        index += 2
    unknown: set[str] = set(values) - {"host", "port", "loop_count", "fps"}
    if unknown:
        unknown_names: str = ", ".join(sorted(unknown))
        raise SystemExit(f"unknown arguments: {unknown_names}")
    main(
        host=values.get("host", "127.0.0.1"),
        port=int(values.get("port", "9911")),
        loop_count=int(values.get("loop_count", "1")),
        fps=int(values.get("fps", "30")),
    )


if __name__ == "__main__":
    try:
        import tyro
    except ImportError:
        _fallback_cli(sys.argv[1:])
    else:
        tyro.cli(main)
