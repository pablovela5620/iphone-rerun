"""Catalog replay preserves the shared capture and each phone layer."""

from pathlib import Path

import rerun as rr

from iphone_rerun.rrd_blueprint import save_layout
from iphone_rerun.rrd_catalog import CaptureCatalog
from iphone_rerun.rrd_control import Session


def test_verified_phone_files_reopen_together_after_catalog_restart(tmp_path: Path) -> None:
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
    for _ in range(2):
        with CaptureCatalog(tmp_path) as catalog:
            catalog.register(session)
            catalog.register(session)
            assert catalog.captures() == ["capture"]
            dataset = catalog.server.client().get_dataset("capture")
            assert dataset.segment_ids() == ["capture"]
            assert dataset.default_blueprint() is not None
            schema = str(dataset.schema())
            assert "left/value" in schema and "right/value" in schema
            assert catalog.recording_url("capture", "https://computer.example").startswith("rerun+https://computer.example/")
