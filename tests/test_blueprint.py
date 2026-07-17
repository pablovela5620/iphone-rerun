"""Smoke tests for camera-mode-specific Rerun layouts."""

import pytest
import rerun.blueprint as rrb

from iphone_rerun.blueprint import make_node_blueprint
from iphone_rerun.streams import CameraMode, dual_rig_entity


@pytest.mark.parametrize(
    ("camera", "transform_entity"),
    [
        (CameraMode.DUAL, dual_rig_entity("phone")),
        (CameraMode.ARKIT, "phone/world/camera"),
    ],
)
def test_pose_transform_is_strict_descendant_of_spatial_view_origin(
    camera: CameraMode,
    transform_entity: str,
) -> None:
    """A spatial view contains, rather than originates at, its pose transform."""
    blueprint: rrb.Blueprint = make_node_blueprint("phone", camera)
    spatial_view: rrb.Spatial3DView = blueprint.root_container.contents[0].contents[0]

    assert transform_entity.startswith(f"{spatial_view.origin}/")


def test_dual_camera_blueprint_places_two_camera_views_over_imu() -> None:
    """Dual mode exposes its rig and two cameras above both IMU plots."""
    blueprint: rrb.Blueprint = make_node_blueprint("phone", CameraMode.DUAL)
    root = blueprint.root_container
    top = root.contents[0]
    bottom = root.contents[1]

    assert isinstance(top, rrb.Horizontal)
    assert isinstance(top.contents[0], rrb.Spatial3DView)
    assert [view.name for view in top.contents] == ["rig", "wide", "ultrawide"]
    assert [view.origin for view in top.contents] == [
        "video",
        "video/phone/wide/pinhole",
        "video/phone/ultrawide/pinhole",
    ]
    assert top.contents[0].contents == ["+ video/phone/**"]
    assert isinstance(bottom, rrb.Horizontal)
    assert [view.name for view in bottom.contents] == ["gyro", "accel"]


def test_dual_camera_blueprint_adds_depth_only_when_seen() -> None:
    """Dual LiDAR upgrades the layout without an empty non-LiDAR pane."""
    without_depth = make_node_blueprint("phone", CameraMode.DUAL)
    with_depth = make_node_blueprint("phone", CameraMode.DUAL, has_depth=True)

    assert [view.name for view in without_depth.root_container.contents[0].contents] == [
        "rig", "wide", "ultrawide"
    ]
    assert [view.name for view in with_depth.root_container.contents[0].contents] == [
        "rig", "wide", "ultrawide", "depth"
    ]
    assert with_depth.root_container.contents[0].contents[-1].origin == (
        "video/phone/wide/pinhole_lowres"
    )


def test_arkit_blueprint_uses_lowres_depth_camera() -> None:
    """ARKit depth and confidence views originate at the scaled pinhole."""
    blueprint: rrb.Blueprint = make_node_blueprint("phone", CameraMode.ARKIT)
    top = blueprint.root_container.contents[0]
    depth_column = top.contents[2]

    assert [view.name for view in depth_column.contents] == ["depth", "confidence"]
    assert [view.origin for view in depth_column.contents] == [
        "phone/world/camera/pinhole_lowres",
        "phone/world/camera/pinhole_lowres",
    ]
