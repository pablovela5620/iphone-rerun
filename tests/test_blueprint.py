"""Smoke tests for camera-mode-specific Rerun layouts."""

import rerun.blueprint as rrb

from iphone_rerun.blueprint import make_node_blueprint


def test_dual_camera_blueprint_places_two_camera_views_over_imu() -> None:
    """Dual mode exposes wide and ultrawide side by side above both IMU plots."""
    blueprint: rrb.Blueprint = make_node_blueprint("phone", "rear-dual")
    root = blueprint.root_container
    top = root.contents[0]
    bottom = root.contents[1]

    assert isinstance(top, rrb.Horizontal)
    assert [view.name for view in top.contents] == ["wide", "ultrawide"]
    assert [view.origin for view in top.contents] == [
        "video/phone/wide",
        "video/phone/ultrawide",
    ]
    assert isinstance(bottom, rrb.Horizontal)
    assert [view.name for view in bottom.contents] == ["gyro", "accel"]
