"""Offline tests for the Gazebo spawn-relative odometry relay's pose math."""

import importlib.util
import math
from pathlib import Path

import pytest

_SIM = Path(__file__).resolve().parents[2] / "ros2_ws" / "src" / "swarm_simulation"
_spec = importlib.util.spec_from_file_location(
    "gz_spawn_relative_odom", _SIM / "scripts" / "gz_spawn_relative_odom.py"
)
relay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(relay)
world_to_spawn_frame = relay.world_to_spawn_frame


def test_world_to_spawn_frame_identity_at_spawn():
    assert world_to_spawn_frame((1.5, 0.0, math.pi), (1.5, 0.0, math.pi)) == pytest.approx(
        (0.0, 0.0, 0.0)
    )


def test_world_to_spawn_frame_forward_motion_yaw_pi():
    # robot_2 spawned facing -x moved 1 m forward
    assert world_to_spawn_frame((0.5, 0.0, math.pi), (1.5, 0.0, math.pi)) == pytest.approx(
        (1.0, 0.0, 0.0)
    )


def test_world_to_spawn_frame_lateral_left_yaw_pi():
    # left of a robot facing -x is world -y
    assert world_to_spawn_frame((1.5, -0.3, math.pi), (1.5, 0.0, math.pi)) == pytest.approx(
        (0.0, 0.3, 0.0)
    )


def test_world_to_spawn_frame_wraps_yaw():
    x, y, yaw = world_to_spawn_frame((1.5, 0.0, -math.pi + 0.1), (1.5, 0.0, math.pi))
    assert yaw == pytest.approx(0.1)


def test_world_to_spawn_frame_yaw_zero_spawn_is_translation():
    assert world_to_spawn_frame((-1.0, 0.2, 0.3), (-1.5, 0.0, 0.0)) == pytest.approx(
        (0.5, 0.2, 0.3)
    )


def test_world_to_spawn_frame_half_turn_maps_to_plus_pi():
    _, _, yaw = world_to_spawn_frame((0.0, 0.0, 0.0), (0.0, 0.0, math.pi))
    assert yaw == pytest.approx(math.pi)


def test_relay_module_imports_without_rclpy():
    assert "rclpy" not in vars(relay)


def test_spawn_mismatch_false_when_at_spawn():
    assert not relay.spawn_mismatch((1.5001, 0.0, math.pi), (1.5, 0.0, math.pi))


def test_spawn_mismatch_true_when_position_off():
    assert relay.spawn_mismatch((1.6, 0.0, math.pi), (1.5, 0.0, math.pi))


def test_spawn_mismatch_true_when_yaw_off_across_wrap():
    # -pi + 0.1 is 0.1 rad from +pi, past the 0.05 rad tolerance
    assert relay.spawn_mismatch((1.5, 0.0, -math.pi + 0.1), (1.5, 0.0, math.pi))


def test_spawn_mismatch_false_when_yaw_within_tolerance_across_wrap():
    assert not relay.spawn_mismatch((1.5, 0.0, -math.pi + 0.01), (1.5, 0.0, math.pi))
