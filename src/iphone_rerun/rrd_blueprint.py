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


def make_blueprint(cameras: Mapping[str, str], confidence: bool, *, live: bool = False, phone: bool = False) -> rrb.Blueprint:
    """Retain shared world, per-phone cameras, shared IMU, and durable statistics."""
    columns: list[rrb.Vertical | rrb.Spatial2DView] = []
    for node_id, mode in cameras.items():
        views: list[rrb.Spatial2DView] = []
        if mode.startswith("rear-dual") or mode == "all":
            for camera in ("wide", "ultrawide", "depth"):
                if camera == "depth" and mode.endswith("-rgb-only"):
                    continue
                views.append(rrb.Spatial2DView(name=camera, origin=f"{node_id}/world/rig/{camera}", contents=["$origin/image"]))
        if not mode.startswith("rear-dual"):
            views.append(rrb.Spatial2DView(name=node_id, origin=f"{node_id}/world/camera/pinhole", contents=["$origin/video"]))
            if not mode.endswith("-rgb-only"):
                views.append(rrb.Spatial2DView(name="depth", origin=f"{node_id}/world/camera/pinhole_lowres", contents=["$origin/depth"]))
            if confidence and not mode.endswith("-rgb-only"):
                views.append(rrb.Spatial2DView(name="confidence", origin=f"{node_id}/world/camera/pinhole_lowres", contents=["$origin/confidence"]))
        if phone:
            plots: list[rrb.TimeSeriesView] = [
                rrb.TimeSeriesView(name=sensor, origin=f"{node_id}/world/imu",
                                   contents=[f"$origin/{sensor}_{axis}" for axis in "xyz"], axis_x=time_axis())
                for sensor in ("accel", "gyro")
            ]
            return rrb.Blueprint(
                rrb.Horizontal(views[0], rrb.Tabs(*views[1:], *plots, active_tab=0), column_shares=[2, 1]),
                rrb.TimePanel(timeline="video", state="collapsed", play_state="following"), collapse_panels=True,
            )
        if len(views) == 1:
            columns.append(views[0])
        else:
            columns.append(rrb.Vertical(views[0], rrb.Horizontal(*views[1:]), row_shares=[2, 1], name=node_id))

    motion: rrb.Vertical = rrb.Vertical(*[
        rrb.TimeSeriesView(name=f"{node} · {sensor}", origin="/",
                           contents=[f"+ {node}/world/imu/{sensor}_{axis}" for axis in "xyz"], axis_x=time_axis())
        for node in cameras for sensor in ("gyro", "accel")
    ], name="IMU")
    world: rrb.Spatial3DView = rrb.Spatial3DView(
        name="World · " + " + ".join(cameras), origin="/",
        contents=[rule for node in cameras for rule in (f"+ {node}/world/**", f"- {node}/world/camera/pinhole_lowres/**")],
        eye_controls=rrb.EyeControls3D(position=[0.66, 0.48, 0.54], look_target=[0, 0, -0.14], eye_up=[0, 1, 0]),
    )
    statistics: list[rrb.TimeSeriesView] = []
    groups: dict[str, list[str]] = {
        "Bytes": ["archive_bytes"],
        "Clock uncertainty (ms)": ["clock_uncertainty_ms"],
    }
    for name, fields in groups.items():
        statistics.append(rrb.TimeSeriesView(name=name, origin="/", contents=[f"+ {node}/recording_statistics/{field}" for node in cameras for field in fields]))
    return rrb.Blueprint(
        rrb.Horizontal(world, rrb.Tabs(
            *columns, motion,
            rrb.Vertical(*statistics, name="Recording statistics"),
            active_tab=0,
        ), column_shares=[1.1, 1]),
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

    for node, mode in cameras.items():
        make_blueprint({node: mode}, confidence, phone=True).save("iphone-rerun", directory / f"{node}.rbl")
    live_layout: rrb.Blueprint = make_blueprint(cameras, confidence, live=True)
    with rr.RecordingStream("iphone-rerun", recording_id=session_id) as recording:
        recording.save(temporary.with_suffix(".rrd"))
        recording.send_blueprint(live_layout)
    temporary.with_suffix(".rrd").replace(directory / "live-layout.rrd")
