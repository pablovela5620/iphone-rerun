"""Shared-world and per-phone Rerun blueprint layouts."""

from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import rerun as rr
import rerun.blueprint as rrb
from rerun.encodings import TimeRange


def _time_axis() -> rrb.archetypes.TimeAxis:
    return rrb.archetypes.TimeAxis(view_range=TimeRange(
        start=rrb.TimeRangeBoundary.cursor_relative(seconds=-5.0),
        end=rrb.TimeRangeBoundary.cursor_relative(seconds=5.0),
    ))


def make_blueprint(cameras: Mapping[str, str], confidence: bool, *, live: bool = False, phone: bool = False) -> rrb.Blueprint:
    columns: list[rrb.Vertical | rrb.Spatial2DView] = []
    for node, mode in cameras.items():
        views: list[rrb.Spatial2DView] = []
        rgb_only: bool = mode.endswith("-rgb-only")
        if mode.startswith("rear-dual") or mode == "all":
            for cam in ("wide", "ultrawide", "depth"):
                if cam != "depth" or not rgb_only:
                    views.append(rrb.Spatial2DView(name=cam, origin=f"{node}/world/rig/{cam}", contents=["$origin/image"]))
        if not mode.startswith("rear-dual"):
            views.append(rrb.Spatial2DView(name=node, origin=f"{node}/world/camera/pinhole", contents=["$origin/video"]))
            if not rgb_only:
                views.append(rrb.Spatial2DView(name="depth", origin=f"{node}/world/camera/pinhole_lowres", contents=["$origin/depth"]))
                if confidence:
                    views.append(rrb.Spatial2DView(name="confidence", origin=f"{node}/world/camera/pinhole_lowres", contents=["$origin/confidence"]))
        if phone:
            plots: list[rrb.TimeSeriesView] = [
                rrb.TimeSeriesView(name=s, origin=f"{node}/world/imu", contents=[f"$origin/{s}_{a}" for a in "xyz"], axis_x=_time_axis())
                for s in ("accel", "gyro")
            ]
            return rrb.Blueprint(
                rrb.Horizontal(views[0], rrb.Tabs(*views[1:], *plots, active_tab=0), column_shares=[2, 1]),
                rrb.TimePanel(timeline="video", state="collapsed", play_state="following"), collapse_panels=True,
            )
        columns.append(views[0] if len(views) == 1 else rrb.Vertical(views[0], rrb.Horizontal(*views[1:]), row_shares=[2, 1], name=node))

    motion: rrb.Vertical = rrb.Vertical(*[
        rrb.TimeSeriesView(name=f"{n} · {s}", origin="/", contents=[f"+ {n}/world/imu/{s}_{a}" for a in "xyz"], axis_x=_time_axis())
        for n in cameras for s in ("gyro", "accel")
    ], name="IMU")
    world: rrb.Spatial3DView = rrb.Spatial3DView(
        name="World · " + " + ".join(cameras), origin="/",
        contents=[rule for n in cameras for rule in (f"+ {n}/world/**", f"- {n}/world/camera/pinhole_lowres/**")],
        eye_controls=rrb.EyeControls3D(position=[0.66, 0.48, 0.54], look_target=[0, 0, -0.14], eye_up=[0, 1, 0]),
    )
    stats: list[rrb.TimeSeriesView] = [
        rrb.TimeSeriesView(name=title, origin="/", contents=[f"+ {n}/recording_statistics/{field}" for n in cameras])
        for title, field in (("Bytes", "archive_bytes"), ("Clock uncertainty (ms)", "clock_uncertainty_ms"))
    ]
    return rrb.Blueprint(
        rrb.Horizontal(world, rrb.Tabs(*columns, motion, rrb.Vertical(*stats, name="Recording statistics"), active_tab=0), column_shares=[1.1, 1]),
        rrb.TimePanel(timeline="video", state="collapsed", play_state="following" if live else "playing"),
        collapse_panels=True,
    )


def _save_rrd(path: Path, session_id: str, layout: rrb.Blueprint) -> None:
    tmp: Path = path.with_name(f".{path.name}-{uuid4().hex}")
    with rr.RecordingStream("iphone-rerun", recording_id=session_id) as rec:
        rec.save(tmp)
        rec.send_blueprint(layout)
    tmp.replace(path)


def save_layout(directory: Path, session_id: str, cameras: Mapping[str, str], confidence: bool) -> None:
    # Browser HTTP loader requires a data recording alongside a blueprint, so emit layout RRDs carrying the shared recording ID.
    directory.mkdir(parents=True, exist_ok=True)
    layout: rrb.Blueprint = make_blueprint(cameras, confidence)
    tmp_rbl: Path = directory / f".layout-{uuid4().hex}.rbl"
    layout.save("iphone-rerun", tmp_rbl)
    tmp_rbl.replace(directory / "blueprint.rbl")
    _save_rrd(directory / "layout.rrd", session_id, layout)
    _save_rrd(directory / "live-layout.rrd", session_id, make_blueprint(cameras, confidence, live=True))
    for node, mode in cameras.items():
        make_blueprint({node: mode}, confidence, phone=True).save("iphone-rerun", directory / f"{node}.rbl")
