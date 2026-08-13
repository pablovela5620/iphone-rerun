"""Composed viewer layout for one shared multi-node recording."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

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


@runtime_checkable
class BlueprintRecordingSink(Protocol):
    """Recording operation required by composed blueprint state."""

    def send_blueprint(self, blueprint: Any) -> None:
        """Send one viewer layout for the recording."""


@dataclass(slots=True)
class BlueprintSender:
    """Deduplicate explicit camera and depth layout transitions."""

    recording: BlueprintRecordingSink
    """Recording receiving viewer blueprints."""
    layouts_by_node: dict[str, BlueprintLayout] = field(default_factory=dict)
    """Latest layout sent for each node."""
    _sent_key: frozenset[BlueprintLayout] | None = None
    """Membership, mode, and depth set represented by the last blueprint."""

    def reset(self, recording: BlueprintRecordingSink) -> None:
        """Reset layout state and switch the recording sink."""
        self.recording = recording
        self.layouts_by_node.clear()
        self._sent_key = None

    def observe_camera(self, node_id: str, camera: CameraMode | str) -> None:
        """Observe a node camera mode, preserving depth only within that mode."""
        existing: BlueprintLayout | None = self.layouts_by_node.get(node_id)
        has_depth: bool = (
            existing.has_depth
            if existing is not None and existing.camera == camera
            else False
        )
        self._send_layout(BlueprintLayout(node_id, camera, has_depth))

    def observe_depth(self, node_id: str, camera: CameraMode | str) -> None:
        """Transition one node's current camera layout to visible depth."""
        self._send_layout(BlueprintLayout(node_id, camera, True))

    def replay(self) -> None:
        """Resend the current composed layout once for a late-joining viewer."""
        if self.layouts_by_node:
            layouts: list[BlueprintLayout] = list(self.layouts_by_node.values())
            self.recording.send_blueprint(make_composed_blueprint(layouts))
            self._sent_key = frozenset(layouts)

    def _send_layout(self, layout: BlueprintLayout) -> None:
        """Send only when one explicit layout transition changes composition."""
        if self.layouts_by_node.get(layout.node_id) == layout:
            return
        self.layouts_by_node[layout.node_id] = layout
        current_key: frozenset[BlueprintLayout] = frozenset(
            self.layouts_by_node.values()
        )
        if self._sent_key != current_key:
            self.recording.send_blueprint(make_composed_blueprint(list(current_key)))
            self._sent_key = current_key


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
