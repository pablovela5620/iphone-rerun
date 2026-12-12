"""Replay verified phone archives as layers of one Rerun catalog recording."""

import hashlib
from pathlib import Path

import tyro
from serde.json import from_json
from rerun.chunk import RrdReader

from rerun.catalog import CatalogClient, DatasetEntry, OnDuplicateSegmentLayer

from iphone_rerun.rrd_control import Session, SessionCatalog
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
        if not session.finished or session.failures or set(session.files) != set(session.node_ids):
            return
        files: tuple[tuple[str, str], ...] = tuple(sorted(session.files.items()))
        if self.registered.get(session.session_id) == files:
            return
        dataset: DatasetEntry = self.dataset
        dataset.register(
            [Path(path).resolve().as_uri() for _, path in files],
            layer_name=[node for node, _ in files],
            on_duplicate=OnDuplicateSegmentLayer.SKIP,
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


def register_copy(directory: Path, manifest: Path, catalog_url: str) -> None:
    """Verify a transferred session directory on the catalog host before indexing it."""
    index: SessionCatalog = from_json(SessionCatalog, manifest.read_text())
    session: Session = next(item for item in index.sessions if item.session_id == directory.name)
    if not session.finished or session.failures or set(session.files) != set(session.node_ids):
        raise ValueError("Incomplete session")
    for node in session.node_ids:
        path: Path = directory / f"{node}.rrd"
        with path.open("rb") as stream:
            digest: str = hashlib.file_digest(stream, "sha256").hexdigest()
        if (digest, path.stat().st_size) != session.finalized[node]:
            raise ValueError(f"Archive mismatch for {node}")
        stores = RrdReader(path).recordings()
        if len(stores) != 1 or stores[0].recording_id != session.session_id or stores[0].application_id != "iphone-rerun":
            raise ValueError(f"Recording identity mismatch for {node}")
        session.files[node] = str(path.resolve())
    CaptureCatalog(directory, catalog_url).register(session)


if __name__ == "__main__":
    tyro.cli(register_copy)
