"""Smoke tests for camera-mode-specific Rerun layouts."""

import rerun.blueprint as rrb

from iphone_rerun.blueprint import make_node_blueprint


def test_dual_camera_blueprint_places_two_camera_views_over_imu() -> None:
    """Dual mode exposes its rig and two cameras above both IMU plots."""
    blueprint: rrb.Blueprint = make_node_blueprint("phone", "rear-dual")
    root = blueprint.root_container
    top = root.contents[0]
    bottom = root.contents[1]

    assert isinstance(top, rrb.Horizontal)
    assert isinstance(top.contents[0], rrb.Spatial3DView)
    assert [view.name for view in top.contents] == ["rig", "wide", "ultrawide"]
    assert [view.origin for view in top.contents] == [
        "video/phone",
        "video/phone/wide",
        "video/phone/ultrawide",
    ]
    assert isinstance(bottom, rrb.Horizontal)
    assert [view.name for view in bottom.contents] == ["gyro", "accel"]


def test_arkit_blueprint_uses_lowres_depth_camera() -> None:
    """ARKit depth and confidence views originate at the scaled pinhole."""
    blueprint: rrb.Blueprint = make_node_blueprint("phone", "arkit-rgb")
    top = blueprint.root_container.contents[0]
    depth_column = top.contents[2]

    assert [view.name for view in depth_column.contents] == ["depth", "confidence"]
    assert [view.origin for view in depth_column.contents] == [
        "phone/world/camera/pinhole_lowres",
        "phone/world/camera/pinhole_lowres",
    ]
