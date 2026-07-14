"""Default viewer layout for one node, live and replayed.

Adapted from rerun-io/examples-monorepo packages/arkitscenes-download
(ingest/blueprint.py): one 3D world view beside the camera and the
synthetic depth/confidence column, IMU plots in a narrow bottom row with
cursor-centered axes, side panels collapsed.
"""

import rerun as rr
import rerun.blueprint as rrb

from iphone_rerun.streams import DUAL_CAMERA

IMU_WINDOW_SECONDS: float = 5.0
"""Half-width of the cursor-centered IMU plot window."""


def _imu_axis() -> rrb.archetypes.TimeAxis:
    """Keep plot X axes to a cursor-centered window instead of the full recording."""
    window: rr.datatypes.TimeRange = rr.datatypes.TimeRange(
        start=rrb.TimeRangeBoundary.cursor_relative(seconds=-IMU_WINDOW_SECONDS),
        end=rrb.TimeRangeBoundary.cursor_relative(seconds=IMU_WINDOW_SECONDS),
    )
    return rrb.archetypes.TimeAxis(view_range=window)


def _camera_views(node_id: str, camera: str) -> rrb.ContainerLike:
    """Camera-mode-specific top row: world + posed views, or flat 2D views."""
    if camera == "arkit-rgb":
        pinhole: str = f"{node_id}/world/camera/pinhole"
        return rrb.Horizontal(
            # No eye override: the viewer's default framing keeps the camera
            # frustum and trajectory in view wherever the phone wanders.
            rrb.Spatial3DView(name="world", origin=f"{node_id}/world"),
            rrb.Spatial2DView(name="camera", origin=pinhole, contents=["$origin/video"]),
            rrb.Vertical(
                rrb.Spatial2DView(name="depth (synthetic)", origin=pinhole, contents=["$origin/depth"]),
                rrb.Spatial2DView(name="confidence (synthetic)", origin=pinhole, contents=["$origin/confidence"]),
            ),
            column_shares=[2.0, 1.6, 1.0],
        )
    if camera == DUAL_CAMERA:
        return rrb.Horizontal(
            rrb.Spatial2DView(name="wide", origin=f"video/{node_id}/wide"),
            rrb.Spatial2DView(name="ultrawide", origin=f"video/{node_id}/ultrawide"),
            column_shares=[1.0, 1.0],
        )
    return rrb.Horizontal(
        rrb.Spatial2DView(name="camera", origin=f"video/{node_id}/ultrawide"),
        rrb.Vertical(
            rrb.Spatial2DView(name="depth (synthetic)", origin=f"depth/{node_id}"),
            rrb.Spatial2DView(name="confidence (synthetic)", origin=f"confidence/{node_id}"),
        ),
        column_shares=[2.6, 1.0],
    )


def make_node_blueprint(node_id: str, camera: str) -> rrb.Blueprint:
    """Build the camera-over-IMU layout for one node's streams."""
    return rrb.Blueprint(
        rrb.Vertical(
            _camera_views(node_id, camera),
            rrb.Horizontal(
                rrb.TimeSeriesView(name="gyro", origin="imu/gyro", axis_x=_imu_axis()),
                rrb.TimeSeriesView(name="accel", origin="imu/accel", axis_x=_imu_axis()),
            ),
            row_shares=[3, 1],
        ),
        collapse_panels=True,
    )
