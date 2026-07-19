"""AprilTag board geometry tests."""

import numpy as np
import pytest

from iphone_rerun.board import AprilTagBoardSpec


def test_makerworld_board_matches_print_geometry_at_scale_1_6() -> None:
    """The configured board maps MakerWorld IDs and physical print dimensions."""
    board: AprilTagBoardSpec = AprilTagBoardSpec.makerworld_6x6().scaled(1.6)

    assert board.ids_grid[0] == (35, 34, 33, 32, 31, 30)
    assert board.ids_grid[-1] == (5, 4, 3, 2, 1, 0)
    assert board.tag_ids == set(range(36))
    assert board.tag_size_m == pytest.approx(0.0256)
    assert board.pitch_m == pytest.approx(0.032)
    assert board.plate_size_m == pytest.approx((0.192, 0.192))
    assert board.tag_center_m(0) == pytest.approx((0.08, -0.08))


def test_tag_rotation_rolls_detection_order_without_moving_tag() -> None:
    """Print rotation changes correspondence order, not physical geometry."""
    upright: AprilTagBoardSpec = AprilTagBoardSpec.single_tag(7, 0.04, tag_rotation_deg=0)
    rotated: AprilTagBoardSpec = AprilTagBoardSpec.single_tag(7, 0.04, tag_rotation_deg=90)

    np.testing.assert_allclose(rotated.tag_corners_board(7), np.roll(upright.tag_corners_board(7), 1, axis=0))
    np.testing.assert_allclose(rotated.board_outline(), upright.board_outline())


def test_board_hash_changes_with_physical_calibration() -> None:
    """Persisted calibration keys distinguish physical board dimensions."""
    board: AprilTagBoardSpec = AprilTagBoardSpec.makerworld_6x6()

    assert board.board_hash() == board.board_hash()
    assert board.board_hash() != board.scaled(1.6).board_hash()


def test_tag_object_points_are_memoized_per_board_rotation() -> None:
    """Repeated solves reuse immutable object corners for one physical board."""
    board: AprilTagBoardSpec = AprilTagBoardSpec.makerworld_6x6().scaled(1.6)

    first: np.ndarray = board.tag_corners_board(14)
    second: np.ndarray = board.tag_corners_board(14)

    assert first is second
    assert not first.flags.writeable


def test_invalid_board_geometry_is_rejected() -> None:
    with pytest.raises(ValueError, match="positive"):
        AprilTagBoardSpec.makerworld_6x6().scaled(0.0)
    with pytest.raises(ValueError, match="unique"):
        AprilTagBoardSpec(rows=1, cols=2, ids_grid=((1, 1),))
