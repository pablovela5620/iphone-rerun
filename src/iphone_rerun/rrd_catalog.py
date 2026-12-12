"""Register verified phone RRDs as layers of one Rerun catalog segment."""

import hashlib
from pathlib import Path

import tyro
from rerun.catalog import CatalogClient, DatasetEntry, OnDuplicateSegmentLayer
from rerun.chunk import RrdReader
from serde.json import from_json

from iphone_rerun.rrd_blueprint import make_blueprint
from iphone_rerun.rrd_control import Session, SessionCatalog


class CaptureCatalog:
    def __init__(self, recording_dir: Path, url: str) -> None:
        self.recording_dir: Path = recording_dir
        self.dataset: DatasetEntry = CatalogClient(url).create_dataset("iphone-captures", exist_ok=True)
        self.cameras: dict[str, str] = {}
        self.confidence: bool = False
        self.registered: dict[str, tuple[tuple[str, str], ...]] = {}

    def register(self, session: Session) -> None:
        if not session.finished or session.failures or set(session.files) != set(session.node_ids):
            return
        files: tuple[tuple[str, str], ...] = tuple(sorted(session.files.items()))
        if self.registered.get(session.session_id) == files:
            return
        self.dataset.register(
            [Path(p).resolve().as_uri() for _, p in files],
            layer_name=[n for n, _ in files],
            on_duplicate=OnDuplicateSegmentLayer.SKIP,
        ).wait()
        for node, mode in session.cameras.items():
            prev: str = self.cameras.get(node, mode)
            self.cameras[node] = mode if prev == mode else "all"
        self.confidence = self.confidence or session.confidence_enabled
        bp: Path = self.recording_dir / "catalog-blueprint.rbl"
        make_blueprint(self.cameras, self.confidence).save("iphone-rerun", bp)
        self.dataset.register_blueprint(bp.resolve().as_uri(), set_default=True)
        self.registered[session.session_id] = files

    def captures(self) -> list[str]:
        return list(reversed(self.registered))


def register_copy(directory: Path, manifest: Path, catalog_url: str) -> None:
    index: SessionCatalog = from_json(SessionCatalog, manifest.read_text())
    session: Session = next(s for s in index.sessions if s.session_id == directory.name)
    if not session.finished or session.failures or set(session.files) != set(session.node_ids):
        raise ValueError("Incomplete session")
    for node in session.node_ids:
        path: Path = directory / f"{node}.rrd"
        with path.open("rb") as f:
            digest: str = hashlib.file_digest(f, "sha256").hexdigest()
        if (digest, path.stat().st_size) != session.finalized[node]:
            raise ValueError(f"Archive mismatch for {node}")
        stores = RrdReader(path).recordings()
        if len(stores) != 1 or stores[0].recording_id != session.session_id or stores[0].application_id != "iphone-rerun":
            raise ValueError(f"Recording identity mismatch for {node}")
        session.files[node] = str(path.resolve())
    CaptureCatalog(directory, catalog_url).register(session)


if __name__ == "__main__":
    tyro.cli(register_copy)
