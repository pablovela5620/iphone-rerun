"""Smoke tests for composed multi-node Rerun layouts."""

import rerun.blueprint as rrb

from iphone_rerun.blueprint import make_composed_blueprint, make_node_blueprint
from iphone_rerun.camera_geometry import BlueprintLayout
from iphone_rerun.streams import CameraMode


def test_single_node_blueprint_has_shared_world_camera_column_and_imu() -> None:
    """One node uses the composed shell while retaining its mode camera panes."""
    blueprint: rrb.Blueprint = make_node_blueprint("phone", CameraMode.ARKIT)
    root: rrb.Vertical = blueprint.root_container
    top: rrb.Horizontal = root.contents[0]
    world: rrb.Spatial3DView = top.contents[0]
    camera_column: rrb.Vertical = top.contents[1]
    imu: rrb.Horizontal = root.contents[1]

    assert world.name == "world"
    assert world.origin == "/"
    assert world.contents == ["+ phone/world/**"]
    assert [view.name for view in camera_column.contents] == ["camera"]
    assert [view.name for view in imu.contents] == ["gyro", "accel"]
    assert imu.contents[0].origin == "imu"
    assert imu.contents[0].contents == ["+ imu/phone/gyro/**"]
    assert imu.contents[1].contents == ["+ imu/phone/accel/**"]


def test_two_nodes_use_side_by_side_camera_columns_and_one_world() -> None:
    """Two nodes place mode-specific 2D columns beside the shared world."""
    blueprint: rrb.Blueprint = make_composed_blueprint(
        [
            BlueprintLayout("phone-b", CameraMode.DUAL, True),
            BlueprintLayout("phone-a", CameraMode.ARKIT, False),
        ]
    )
    top: rrb.Horizontal = blueprint.root_container.contents[0]
    cameras: rrb.Horizontal = top.contents[1]

    assert isinstance(top.contents[0], rrb.Spatial3DView)
    assert top.contents[0].contents == ["+ phone-a/world/**", "+ video/phone-b/**"]
    assert isinstance(cameras, rrb.Horizontal)
    assert [column.name for column in cameras.contents] == ["phone-a", "phone-b"]
    assert all(isinstance(column, rrb.Vertical) for column in cameras.contents)
    assert not any(
        isinstance(view, rrb.Spatial3DView)
        for column in cameras.contents
        for view in column.contents
    )


def test_three_nodes_use_tabs_of_camera_columns() -> None:
    """Three or more nodes avoid a squeezed camera grid by using tabs."""
    blueprint: rrb.Blueprint = make_composed_blueprint(
        [
            BlueprintLayout("phone-c", CameraMode.ULTRAWIDE, False),
            BlueprintLayout("phone-a", CameraMode.ARKIT, False),
            BlueprintLayout("phone-b", CameraMode.DUAL, False),
        ]
    )
    cameras: rrb.Tabs = blueprint.root_container.contents[0].contents[1]

    assert isinstance(cameras, rrb.Tabs)
    assert [column.name for column in cameras.contents] == ["phone-a", "phone-b", "phone-c"]


def test_dual_depth_pane_only_appears_after_depth_is_seen() -> None:
    """Dual LiDAR upgrades only its node's camera column."""
    without_depth: rrb.Blueprint = make_node_blueprint("phone", CameraMode.DUAL)
    with_depth: rrb.Blueprint = make_node_blueprint("phone", CameraMode.DUAL, has_depth=True)
    without_column: rrb.Vertical = without_depth.root_container.contents[0].contents[1]
    with_column: rrb.Vertical = with_depth.root_container.contents[0].contents[1]

    assert [view.name for view in without_column.contents] == ["wide", "ultrawide"]
    assert [view.name for view in with_column.contents] == ["wide", "ultrawide", "depth"]


def test_arkit_depth_panes_only_appear_after_depth_is_seen() -> None:
    """Non-LiDAR arkit nodes get no empty depth or confidence panes."""
    without_depth: rrb.Blueprint = make_node_blueprint("phone", CameraMode.ARKIT)
    with_depth: rrb.Blueprint = make_node_blueprint("phone", CameraMode.ARKIT, has_depth=True)
    without_column: rrb.Vertical = without_depth.root_container.contents[0].contents[1]
    with_column: rrb.Vertical = with_depth.root_container.contents[0].contents[1]

    assert [view.name for view in without_column.contents] == ["camera"]
    assert [view.name for view in with_column.contents] == ["camera", "depth", "confidence"]
