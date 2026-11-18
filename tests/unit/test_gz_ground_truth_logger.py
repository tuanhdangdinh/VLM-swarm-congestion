"""Offline tests for the Gazebo ground-truth logger's parse and score helpers."""

import importlib.util
import math
from pathlib import Path

import pytest

_SIM = Path(__file__).resolve().parents[2] / "ros2_ws" / "src" / "swarm_simulation"
_spec = importlib.util.spec_from_file_location(
    "gz_ground_truth_logger", _SIM / "scripts" / "gz_ground_truth_logger.py"
)
gt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gt)


def _yaw_quat(yaw: float) -> tuple[float, float, float, float]:
    return (0.0, 0.0, math.sin(yaw / 2), math.cos(yaw / 2))


def test_quaternion_to_yaw_recovers_heading():
    assert gt.quaternion_to_yaw(*_yaw_quat(2.0)) == pytest.approx(2.0)


def test_poses_from_transforms_keeps_only_named_models():
    transforms = [
        ("robot_1", 1.0, 2.0, *_yaw_quat(0.5)),
        ("robot_1::base_link", 9.0, 9.0, *_yaw_quat(0.0)),
        ("ground_plane", 0.0, 0.0, *_yaw_quat(0.0)),
    ]
    poses = gt.poses_from_transforms(transforms, ["robot_1", "robot_2"])
    assert list(poses) == ["robot_1"]
    assert poses["robot_1"] == pytest.approx((1.0, 2.0, 0.5))


def test_score_uses_last_record_per_robot():
    records = [
        gt.make_record(1.0, 0.5, "robot_1", (0.0, 0.0, 0.0)),
        gt.make_record(2.0, 1.0, "robot_1", (2.4, 0.1, 0.0)),
    ]
    result = gt.score(records, {"robot_1": (2.5, 0.0)}, tolerance_m=0.25)
    assert result["robot_1"]["distance_m"] == pytest.approx(math.hypot(0.1, 0.1), abs=1e-3)
    assert result["robot_1"]["arrived"] is True


def test_score_marks_far_robot_not_arrived():
    records = [gt.make_record(1.0, None, "robot_1", (-2.36, -2.01, 0.0))]
    result = gt.score(records, {"robot_1": (2.5, 0.0)})
    assert result["robot_1"]["arrived"] is False


def test_score_reports_missing_robot_as_not_arrived():
    result = gt.score([], {"robot_2": (-2.5, 0.0)})
    assert result["robot_2"] == {
        "goal": [-2.5, 0.0],
        "final": None,
        "distance_m": None,
        "arrived": False,
    }


def test_load_goals_reads_initial_tasks(tmp_path):
    cfg = tmp_path / "orch.yaml"
    cfg.write_text("initial_tasks:\n  robot_1: { task: t, goal: [2.5, 0.0] }\n")
    assert gt.load_goals(cfg) == {"robot_1": (2.5, 0.0)}


def test_parse_pose_v_json_keeps_robot_with_zero_defaults():
    line = (
        '{"header":{"stamp":{"sec":"24","nsec":500000000}},"pose":['
        '{"name":"robot_1","id":16,"position":{"x":-1.5},"orientation":{"w":1}},'
        '{"name":"base_footprint","id":17,"position":{},"orientation":{"w":1}}]}'
    )
    sim_time, poses = gt.parse_pose_v_json(line, ["robot_1", "robot_2"])
    assert sim_time == pytest.approx(24.5)
    assert poses == {"robot_1": pytest.approx((-1.5, 0.0, 0.0))}
