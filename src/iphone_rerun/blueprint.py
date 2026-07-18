"""Default viewer layout for one node, live and replayed.

Adapted from rerun-io/examples-monorepo packages/arkitscenes-download
(ingest/blueprint.py): one 3D world view beside the camera and the
depth/confidence column, IMU plots in a narrow bottom row with
cursor-centered axes, side panels collapsed.
"""

import rerun as rr
import rerun.blueprint as rrb

from iphone_rerun.streams import (
    CameraMode,
    arkit_pinhole_entity,
    arkit_pinhole_lowres_entity,
    dual_camera_entity,
    dual_pinhole_entity,
    dual_pinhole_lowres_entity,
    dual_rig_entity,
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


def _camera_views(
    node_id: str, camera: CameraMode | str, *, has_depth: bool
) -> rrb.ContainerLike:
    """Camera-mode-specific top row: world + posed views, or flat 2D views."""
    match camera:
        case CameraMode.ARKIT:
            pinhole: str = arkit_pinhole_entity(node_id)
            lowres_pinhole: str = arkit_pinhole_lowres_entity(node_id)
            return rrb.Horizontal(
                # No eye override: the viewer's default framing keeps the camera
                # frustum and trajectory in view wherever the phone wanders.
                rrb.Spatial3DView(name="world", origin=f"{node_id}/world"),
                rrb.Spatial2DView(name="camera", origin=pinhole, contents=["$origin/video"]),
                rrb.Vertical(
                    rrb.Spatial2DView(name="depth", origin=lowres_pinhole, contents=["$origin/depth"]),
                    rrb.Spatial2DView(name="confidence", origin=lowres_pinhole, contents=["$origin/confidence"]),
                ),
                column_shares=[2.0, 1.6, 1.0],
            )
        case CameraMode.DUAL:
            views: list[rrb.Spatial2DView | rrb.Spatial3DView] = [
                # The static rig also hosts dual-mode LiDAR when that stream lands.
                rrb.Spatial3DView(
                    name="rig",
                    origin="video",
                    contents=[f"+ {dual_rig_entity(node_id)}/**"],
                ),
                rrb.Spatial2DView(name="wide", origin=dual_pinhole_entity(node_id, "wide")),
                rrb.Spatial2DView(name="ultrawide", origin=dual_pinhole_entity(node_id, "ultrawide")),
            ]
            if has_depth:
                views.append(
                    rrb.Spatial2DView(
                        name="depth",
                        origin=dual_pinhole_lowres_entity(node_id),
                        contents=["$origin/depth"],
                    )
                )
            return rrb.Horizontal(*views, column_shares=[2.0] + [1.6] * (len(views) - 1))
        case CameraMode.ULTRAWIDE:
            # Retained for replaying pre-V4.5 single-ultrawide recordings.
            return rrb.Horizontal(
                rrb.Spatial2DView(name="camera", origin=dual_camera_entity(node_id, "ultrawide")),
                rrb.Vertical(
                    rrb.Spatial2DView(name="depth (synthetic)", origin=f"depth/{node_id}"),
                    rrb.Spatial2DView(name="confidence (synthetic)", origin=f"confidence/{node_id}"),
                ),
                column_shares=[2.6, 1.0],
            )
        case _:
            # Historical camera strings used the unnamed trailing fallback.
            return rrb.Horizontal(
                rrb.Spatial2DView(name="camera", origin=dual_camera_entity(node_id, "ultrawide")),
                rrb.Vertical(
                    rrb.Spatial2DView(name="depth (synthetic)", origin=f"depth/{node_id}"),
                    rrb.Spatial2DView(name="confidence (synthetic)", origin=f"confidence/{node_id}"),
                ),
                column_shares=[2.6, 1.0],
            )


def make_node_blueprint(
    node_id: str, camera: CameraMode | str, *, has_depth: bool = False
) -> rrb.Blueprint:
    """Build the camera-over-IMU layout for one node's streams."""
    return rrb.Blueprint(
        rrb.Vertical(
            _camera_views(node_id, camera, has_depth=has_depth),
            rrb.Horizontal(
                rrb.TimeSeriesView(name="gyro", origin="imu/gyro", axis_x=_imu_axis()),
                rrb.TimeSeriesView(name="accel", origin="imu/accel", axis_x=_imu_axis()),
            ),
            row_shares=[3, 1],
        ),
        collapse_panels=True,
    )
