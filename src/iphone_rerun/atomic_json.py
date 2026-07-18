"""Crash-safe pyserde JSON persistence shared by coordinator components."""

import os
from collections.abc import Callable
from pathlib import Path

from serde.json import to_json


def write_json_atomic(
    path: Path,
    value: object,
    fsync: Callable[[int], None] = os.fsync,
) -> None:
    """Serialize a pyserde value with file fsync followed by atomic rename.

    The parent directory is fsynced after the rename so the entry itself is
    durable, not just the bytes. ``fsync`` is injectable for failure tests.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as output:
            output.write(to_json(value))
            output.flush()
            fsync(output.fileno())
        temporary.replace(path)
        directory_fd: int = os.open(path.parent, os.O_RDONLY)
        try:
            fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)
