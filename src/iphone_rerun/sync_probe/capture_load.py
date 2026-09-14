"""Read per-camera encoded video samples directly from canonical RRD files."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
from rerun.experimental import Chunk, RrdReader


@dataclass(frozen=True, slots=True)
class EncodedVideoSample:
    """One H.264 access unit with its recorded synchronized timestamp."""

    timestamp_ns: int
    payload: bytes
    keyframe: bool


def load_capture(paths: Sequence[Path], *, timeline: str = "video") -> dict[str, dict[str, list[EncodedVideoSample]]]:
    """Read video by node/entity without remapping the stored shared timeline."""
    streams: dict[str, dict[str, list[EncodedVideoSample]]] = defaultdict(lambda: defaultdict(list))
    path: Path
    for path in paths:
        chunk: Chunk
        for chunk in RrdReader(path).stream().filter(has_timeline=timeline):
            batch: pa.RecordBatch = chunk.to_record_batch()
            if "VideoStream:sample" not in batch.schema.names:
                continue
            entity: str = chunk.entity_path
            node: str = entity.strip("/").split("/")[0]
            times: list[int] = batch.column(timeline).cast(pa.int64()).to_pylist()
            samples: pa.Array = batch.column("VideoStream:sample")
            keyframes: pa.Array | None = (
                batch.column("VideoStream:is_keyframe")
                if "VideoStream:is_keyframe" in batch.schema.names else None
            )
            index: int
            timestamp: int
            for index, timestamp in enumerate(times):
                sample_values: list[list[int]] | None = samples[index].as_py()
                if not sample_values:
                    continue
                key_values: list[bool] | None = None if keyframes is None else keyframes[index].as_py()
                streams[node][entity].append(EncodedVideoSample(
                    timestamp_ns=timestamp, payload=bytes(sample_values[0]),
                    keyframe=bool(key_values and key_values[0]),
                ))
    if not streams:
        raise ValueError(f"no VideoStream samples on timeline {timeline!r}")
    return dict(streams)


def select_stream(streams: dict[str, list[EncodedVideoSample]], requested: str | None) -> str:
    """Choose ARKit or wide video, or a requested entity-path suffix."""
    if requested is not None:
        matches: list[str] = [entity for entity in streams if entity.endswith(requested)]
        if len(matches) != 1:
            raise ValueError(f"expected one video entity matching {requested!r}, found {matches}")
        return matches[0]
    for suffix in ("/world/camera/pinhole/video", "/world/camera/image", "/world/rig/wide/image"):
        for entity in streams:
            if entity.endswith(suffix):
                return entity
    return max(streams, key=lambda entity: len(streams[entity]))
