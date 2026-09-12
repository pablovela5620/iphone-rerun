"""Replay verified phone archives as layers of one Rerun catalog recording."""

from pathlib import Path
from types import TracebackType
from typing import Self
from urllib.parse import urlsplit

import rerun as rr
from rerun.catalog import DatasetEntry, OnDuplicateSegmentLayer

from iphone_rerun.rrd_control import Session


class CaptureCatalog:
    """Rebuild a disposable catalog from the durable, verified capture index."""

    def __init__(self, recording_dir: Path) -> None:
        self.recording_dir: Path = recording_dir
        self.server: rr.server.Server = rr.server.Server(host="127.0.0.1")
        self.registered: dict[str, tuple[tuple[str, str], ...]] = {}

    def register(self, session: Session) -> None:
        """Index only sealed, verified files; retain one layer per phone."""
        if not session.finished or not session.files:
            return
        files: tuple[tuple[str, str], ...] = tuple(sorted(session.files.items()))
        if self.registered.get(session.session_id) == files:
            return
        dataset: DatasetEntry = self.server.client().create_dataset(session.session_id, exist_ok=True)
        dataset.register(
            [Path(path).resolve().as_uri() for _, path in files],
            layer_name=[node for node, _ in files],
            on_duplicate=OnDuplicateSegmentLayer.REPLACE,
        ).wait()
        dataset.register_blueprint((self.recording_dir / session.session_id / "blueprint.rbl").resolve().as_uri(), set_default=True)
        self.registered[session.session_id] = files

    def captures(self) -> list[str]:
        """List successfully registered captures, newest registration first."""
        return list(reversed(self.registered))

    def recording_url(self, session_id: str, browser_origin: str) -> str:
        """Use the browser's same-origin gateway for catalog replay."""
        if session_id not in self.registered:
            raise ValueError("Capture is not registered")
        dataset: DatasetEntry = self.server.client().get_dataset(session_id)
        url: str = dataset.segment_url(session_id)
        path: str = urlsplit(url.removeprefix("rerun+")).path
        query: str = urlsplit(url.removeprefix("rerun+")).query
        return f"rerun+{browser_origin}{path}" + (f"?{query}" if query else "")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None) -> None:
        self.server.shutdown()
