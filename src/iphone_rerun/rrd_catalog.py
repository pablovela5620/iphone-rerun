"""Replay verified phone archives as layers of one Rerun catalog recording."""

from pathlib import Path
from urllib.parse import urlsplit

from rerun.catalog import CatalogClient, DatasetEntry, OnDuplicateSegmentLayer

from iphone_rerun.rrd_control import Session
from iphone_rerun.rrd_blueprint import make_blueprint


class CaptureCatalog:
    """Register verified captures in one dataset on an existing Rerun server."""

    def __init__(self, recording_dir: Path, url: str) -> None:
        self.recording_dir: Path = recording_dir
        self.url: str = url
        self.client: CatalogClient = CatalogClient(url)
        self.dataset: DatasetEntry = self.client.create_dataset("iphone-captures", exist_ok=True)
        self.cameras: dict[str, str] = {}
        self.confidence: bool = False
        self.registered: dict[str, tuple[tuple[str, str], ...]] = {}

    def register(self, session: Session) -> None:
        """Index only sealed, verified files; retain one layer per phone."""
        if not session.finished or not session.files:
            return
        files: tuple[tuple[str, str], ...] = tuple(sorted(session.files.items()))
        if self.registered.get(session.session_id) == files:
            return
        dataset: DatasetEntry = self.dataset
        dataset.register(
            [Path(path).resolve().as_uri() for _, path in files],
            layer_name=[node for node, _ in files],
            on_duplicate=OnDuplicateSegmentLayer.REPLACE,
        ).wait()
        # One dataset blueprint covers the union of recorded phones and modes.
        for node, mode in session.cameras.items():
            previous: str = self.cameras.get(node, mode)
            self.cameras[node] = mode if previous == mode else "all"
        self.confidence = self.confidence or session.confidence_enabled
        blueprint: Path = self.recording_dir / "catalog-blueprint.rbl"
        make_blueprint(self.cameras, self.confidence).save("iphone-rerun", blueprint)
        dataset.register_blueprint(blueprint.resolve().as_uri(), set_default=True)
        self.registered[session.session_id] = files

    def captures(self) -> list[str]:
        """List successfully registered captures, newest registration first."""
        return list(reversed(self.registered))

    def recording_url(self, session_id: str, browser_origin: str) -> str:
        """Use the browser's same-origin gateway for catalog replay."""
        if session_id not in self.registered:
            raise ValueError("Capture is not registered")
        dataset: DatasetEntry = self.dataset
        url: str = dataset.segment_url(session_id)
        path: str = urlsplit(url.removeprefix("rerun+")).path
        query: str = urlsplit(url.removeprefix("rerun+")).query
        return f"rerun+{browser_origin}{path}" + (f"?{query}" if query else "")
