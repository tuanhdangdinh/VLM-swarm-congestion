"""Offline tests for the Gazebo head-on probe launch file's spawn parsing."""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_LAUNCH = (
    Path(__file__).resolve().parents[2]
    / "ros2_ws" / "src" / "swarm_simulation" / "launch" / "gz_head_on_probe.launch.py"
)
_STUBBED = (
    "ament_index_python", "ament_index_python.packages", "launch", "launch.actions",
    "launch.conditions", "launch.substitutions", "launch_ros", "launch_ros.actions",
)


@pytest.fixture
def probe_launch(monkeypatch):
    # ROS launch packages are not installed on the host; parse_spawns needs none of them.
    for name in _STUBBED:
        stub = types.ModuleType(name)
        stub.__getattr__ = lambda attr: object
        monkeypatch.setitem(sys.modules, name, stub)
    spec = importlib.util.spec_from_file_location("gz_head_on_probe_launch", _LAUNCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_spawns_pairs_ids_with_poses(probe_launch):
    out = probe_launch.parse_spawns("robot_1,robot_2", "-1.5,0,0;1.5,0,3.141592653589793")
    assert out == {"robot_1": (-1.5, 0.0, 0.0), "robot_2": (1.5, 0.0, 3.141592653589793)}


def test_parse_spawns_rejects_count_mismatch(probe_launch):
    with pytest.raises(ValueError, match="2 robot_ids but 1 spawns"):
        probe_launch.parse_spawns("robot_1,robot_2", "-1.5,0,0")


def test_parse_spawns_rejects_malformed_triple(probe_launch):
    with pytest.raises(ValueError, match="must be x,y,yaw"):
        probe_launch.parse_spawns("robot_1", "-1.5,0")
