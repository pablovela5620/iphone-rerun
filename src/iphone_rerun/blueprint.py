"""Composed viewer layout for one shared multi-node recording."""

from collections.abc import Sequence

import rerun as rr
import rerun.blueprint as rrb

from iphone_rerun.camera_geometry import BlueprintLayout
from iphone_rerun.streams import (
    CameraMode,
    arkit_pinhole_entity,
    arkit_pinhole_lowres_entity,
    dual_camera_entity,
    dual_pinhole_entity,
    dual_pinhole_lowres_entity,
)

IMU_WINDOW_SECONDS: float = 5.0
"""Half-width of the cursor-centered IMU plot window."""


def _imu_axis() -> rrb.archetypes.TimeAxis:
    """Keep plot X axes to a cursor-centered window instead of the full recording."""
    window: rr.datatypes.TimeRange = rr.datatypes.TimeRange(
        start=rrb.TimeRangeBoundary.cursor_relative(seconds=-IMU_WINDOW_SECONDS),
        end=rrb.TimeRangeBoundary.cursor_relative(seconds=IMU_WINDOW_SECONDS),
    )
    return rrb.archetypes.TimeAxis(view_range=window)


def _camera_column(layout: BlueprintLayout) -> rrb.Vertical:
    """Build one node's mode-specific 2D video and depth column."""
    node_id: str = layout.node_id
    match layout.camera:
        case CameraMode.ARKIT:
            pinhole: str = arkit_pinhole_entity(node_id)
            lowres_pinhole: str = arkit_pinhole_lowres_entity(node_id)
            arkit_views: list[rrb.Spatial2DView] = [
                rrb.Spatial2DView(name="camera", origin=pinhole, contents=["$origin/video"]),
            ]
            if layout.has_depth:
                arkit_views.append(
                    rrb.Spatial2DView(name="depth", origin=lowres_pinhole, contents=["$origin/depth"])
                )
                arkit_views.append(
                    rrb.Spatial2DView(
                        name="confidence", origin=lowres_pinhole, contents=["$origin/confidence"]
                    )
                )
            return rrb.Vertical(
                *arkit_views,
                row_shares=[2.0] + [1.0] * (len(arkit_views) - 1),
                name=node_id,
            )
        case CameraMode.DUAL:
            views: list[rrb.Spatial2DView] = [
                rrb.Spatial2DView(name="wide", origin=dual_pinhole_entity(node_id, "wide")),
                rrb.Spatial2DView(name="ultrawide", origin=dual_pinhole_entity(node_id, "ultrawide")),
            ]
            if layout.has_depth:
                views.append(
                    rrb.Spatial2DView(
                        name="depth",
                        origin=dual_pinhole_lowres_entity(node_id),
                        contents=["$origin/depth"],
                    )
                )
            return rrb.Vertical(*views, name=node_id)
        case CameraMode.ULTRAWIDE:
            # Retained for replaying pre-V4.5 single-ultrawide recordings.
            return rrb.Vertical(
                rrb.Spatial2DView(name="camera", origin=dual_camera_entity(node_id, "ultrawide")),
                rrb.Spatial2DView(name="depth (synthetic)", origin=f"depth/{node_id}"),
                rrb.Spatial2DView(name="confidence (synthetic)", origin=f"confidence/{node_id}"),
                row_shares=[2.0, 1.0, 1.0],
                name=node_id,
            )
        case _:
            # Historical camera strings used the unnamed trailing fallback.
            return rrb.Vertical(
                rrb.Spatial2DView(name="camera", origin=dual_camera_entity(node_id, "ultrawide")),
                rrb.Spatial2DView(name="depth (synthetic)", origin=f"depth/{node_id}"),
                rrb.Spatial2DView(name="confidence (synthetic)", origin=f"confidence/{node_id}"),
                row_shares=[2.0, 1.0, 1.0],
                name=node_id,
            )


def make_composed_blueprint(layouts: Sequence[BlueprintLayout]) -> rrb.Blueprint:
    """Build one shared-world, adaptive-camera blueprint for all nodes."""
    ordered_layouts: list[BlueprintLayout] = sorted(layouts, key=lambda layout: layout.node_id)
    if not ordered_layouts:
        raise ValueError("composed blueprint requires at least one node")
    world_contents: list[str] = [
        f"+ {layout.node_id}/world/**"
        if layout.camera == CameraMode.ARKIT
        else f"+ video/{layout.node_id}/**"
        for layout in ordered_layouts
    ]
    columns: list[rrb.Vertical] = [_camera_column(layout) for layout in ordered_layouts]
    cameras: rrb.Vertical | rrb.Horizontal | rrb.Tabs
    if len(columns) == 1:
        cameras = columns[0]
    elif len(columns) == 2:
        cameras = rrb.Horizontal(*columns)
    else:
        cameras = rrb.Tabs(*columns)
    gyro_contents: list[str] = [f"+ imu/{layout.node_id}/gyro/**" for layout in ordered_layouts]
    accel_contents: list[str] = [f"+ imu/{layout.node_id}/accel/**" for layout in ordered_layouts]
    return rrb.Blueprint(
        rrb.Vertical(
            rrb.Horizontal(
                rrb.Spatial3DView(name="world", origin="/", contents=world_contents),
                cameras,
                column_shares=[2.0, 3.0],
            ),
            rrb.Horizontal(
                rrb.TimeSeriesView(name="gyro", origin="imu", contents=gyro_contents, axis_x=_imu_axis()),
                rrb.TimeSeriesView(name="accel", origin="imu", contents=accel_contents, axis_x=_imu_axis()),
            ),
            row_shares=[3, 1],
        ),
        collapse_panels=True,
    )


def make_node_blueprint(
    node_id: str, camera: CameraMode | str, *, has_depth: bool = False
) -> rrb.Blueprint:
    """Build the composed layout for a legacy single-node replay."""
    return make_composed_blueprint([BlueprintLayout(node_id, camera, has_depth)])
