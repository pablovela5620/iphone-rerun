"""Catalog replay preserves the shared capture and each phone layer."""

import hashlib
from pathlib import Path

import pytest
from serde.json import to_json

import rerun as rr

from iphone_rerun.rrd_blueprint import save_layout
from iphone_rerun.rrd_catalog import CaptureCatalog, register_copy
from iphone_rerun.rrd_control import Session, SessionCatalog


def test_captures_share_external_dataset_across_client_restarts(tmp_path: Path) -> None:
    session: Session = Session("capture", ["left", "right"], True, False, cameras={"left": "arkit-rgb", "right": "arkit-rgb"}, stopping=True)
    directory: Path = tmp_path / session.session_id
    save_layout(directory, session.session_id, session.cameras, False)
    for node in session.node_ids:
        path: Path = directory / f"{node}.rrd"
        with rr.RecordingStream("iphone-rerun", recording_id=session.session_id) as recording:
            recording.save(path)
            recording.set_time("video", duration=1.0)
            recording.log(f"{node}/value", rr.Scalars(1.0))
        session.files[node] = str(path)
    with rr.server.Server(host="127.0.0.1") as server:
        for _ in range(2):
            catalog: CaptureCatalog = CaptureCatalog(tmp_path, server.url())
            catalog.register(session)
            catalog.register(session)
            second: Session = Session("second", ["left"], True, False, cameras={"left": "arkit-rgb"}, stopping=True)
            second_dir: Path = tmp_path / "second"
            save_layout(second_dir, "second", second.cameras, False)
            if not (second_dir / "left.rrd").exists():
                with rr.RecordingStream("iphone-rerun", recording_id="second") as recording:
                    recording.save(second_dir / "left.rrd")
                    recording.log("left/value", rr.Scalars(2.0))
            second.files["left"] = str(second_dir / "left.rrd")
            catalog.register(second)
            assert catalog.captures() == ["second", "capture"]
            assert list(server.client().dataset_names()) == ["iphone-captures"]
            dataset = server.client().get_dataset("iphone-captures")
            assert set(dataset.segment_ids()) == {"capture", "second"}
            assert dataset.default_blueprint() is not None
            schema = str(dataset.schema())
            assert "left/value" in schema and "right/value" in schema
        for node, file in session.files.items():
            data = Path(file).read_bytes()
            session.finalized[node] = (hashlib.sha256(data).hexdigest(), len(data))
        manifest = tmp_path / "catalog.json"
        manifest.write_text(to_json(SessionCatalog([session], None)))
        register_copy(directory, manifest, server.url())
        (directory / "left.rrd").write_bytes(b"truncated")
        with pytest.raises(ValueError, match="left"):
            register_copy(directory, manifest, server.url())
