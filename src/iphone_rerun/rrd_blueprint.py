"""The established shared-world layout, mapped to phone-authored RRD entities."""

from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import rerun as rr

from rerun.encodings import TimeRange
import rerun.blueprint as rrb


def time_axis() -> rrb.archetypes.TimeAxis:
    """Keep IMU plots in the established cursor-centered ten-second window."""
    return rrb.archetypes.TimeAxis(view_range=TimeRange(
        start=rrb.TimeRangeBoundary.cursor_relative(seconds=-5.0),
        end=rrb.TimeRangeBoundary.cursor_relative(seconds=5.0),
    ))


def make_blueprint(cameras: Mapping[str, str], confidence: bool, *, live: bool = False) -> rrb.Blueprint:
    """Retain shared world, per-phone cameras, shared IMU, and durable statistics."""
    columns: list[rrb.Vertical] = []
    for node_id, mode in sorted(cameras.items()):
        views: list[rrb.Spatial2DView] = []
        if mode in ("rear-dual", "all"):
            for camera in ("wide", "ultrawide", "depth"):
                views.append(rrb.Spatial2DView(name=camera, origin=f"{node_id}/world/rig/{camera}", contents=["$origin/image"]))
        if mode != "rear-dual":
            views.append(rrb.Spatial2DView(name="camera", origin=f"{node_id}/world/camera/pinhole", contents=["$origin/video"]))
            views.append(rrb.Spatial2DView(name="depth", origin=f"{node_id}/world/camera/pinhole_lowres", contents=["$origin/depth"]))
            if confidence:
                views.append(rrb.Spatial2DView(name="confidence", origin=f"{node_id}/world/camera/pinhole_lowres", contents=["$origin/confidence"]))
        columns.append(rrb.Vertical(*views, row_shares=[2.0, *([1.0] * (len(views) - 1))], name=node_id))
    camera_views: rrb.Vertical | rrb.Horizontal | rrb.Tabs
    if len(columns) == 1:
        camera_views = columns[0]
    elif len(columns) == 2:
        camera_views = rrb.Horizontal(*columns)
    else:
        camera_views = rrb.Tabs(*columns)
    capture: rrb.Vertical = rrb.Vertical(
        rrb.Horizontal(
            rrb.Spatial3DView(name="world", origin="/", contents=[f"+ {node}/world/**" for node in cameras]),
            camera_views,
            column_shares=[2.0, 3.0],
        ),
        rrb.Horizontal(*[
            rrb.TimeSeriesView(name=sensor, origin="/", contents=[f"+ {node}/world/imu/{sensor}_{axis}" for node in cameras for axis in "xyz"], axis_x=time_axis())
            for sensor in ("gyro", "accel")
        ]),
        row_shares=[3.0, 1.0],
        name="Capture",
    )
    statistics: list[rrb.TimeSeriesView] = []
    groups: dict[str, list[str]] = {
        "Preview rate (Mbps)": ["preview_mbps"],
        "Bytes": ["preview_bytes_sent", "archive_bytes"],
        "Dropped video frames": ["preview_frames_dropped"],
        "Clock uncertainty (ms)": ["clock_uncertainty_ms"],
    }
    for name, fields in groups.items():
        statistics.append(rrb.TimeSeriesView(name=name, origin="/", contents=[f"+ {node}/recording_statistics/{field}" for node in cameras for field in fields]))
    return rrb.Blueprint(
        rrb.Tabs(
            capture,
            rrb.Vertical(rrb.Grid(*statistics, grid_columns=2), rrb.TextLogView(name="Errors", origin="/", contents=[f"+ {node}/recording_statistics/errors" for node in cameras]), row_shares=[3.0, 1.0], name="Recording statistics"),
        ),
        rrb.TimePanel(timeline="video", state="collapsed", play_state="following" if live else "playing"),
        collapse_panels=True,
    )


def save_layout(directory: Path, session_id: str, cameras: Mapping[str, str], confidence: bool) -> None:
    """Save a portable blueprint and a browser-loadable stream for its recording.

    The web viewer's HTTP loader expects a data recording; a pure RBL has only
    blueprint stores. The layout RRD includes the shared recording metadata so
    the loader can apply this blueprint alongside the original phone files.
    """
    layout: rrb.Blueprint = make_blueprint(cameras, confidence)
    directory.mkdir(parents=True, exist_ok=True)
    temporary: Path = directory / f".layout-{uuid4().hex}"
    layout.save("iphone-rerun", temporary.with_suffix(".rbl"))
    with rr.RecordingStream("iphone-rerun", recording_id=session_id) as recording:
        recording.save(temporary.with_suffix(".rrd"))
        recording.send_blueprint(layout)
    temporary.with_suffix(".rbl").replace(directory / "blueprint.rbl")
    temporary.with_suffix(".rrd").replace(directory / "layout.rrd")

    live_layout: rrb.Blueprint = make_blueprint(cameras, confidence, live=True)
    with rr.RecordingStream("iphone-rerun", recording_id=session_id + "-preview") as recording:
        recording.save(temporary.with_suffix(".rrd"))
        recording.send_blueprint(live_layout)
    temporary.with_suffix(".rrd").replace(directory / "live-layout.rrd")
