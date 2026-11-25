"""Offline check that the Gazebo intersection world, scenario table and Isaac yaml agree."""

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORLD = _ROOT / "ros2_ws/src/swarm_simulation/worlds/intersection_probe.sdf"
_SCRIPT = _ROOT / "scripts/gz_closed_loop.sh"
_SCENARIO = _ROOT / "isaac/config/scenarios/intersection_bottleneck.yaml"


def _world_spawns() -> dict[str, tuple[float, ...]]:
    root = ET.parse(_WORLD).getroot()
    out = {}
    for model in root.iter("model"):
        name = model.get("name", "")
        if name.startswith("robot_"):
            pose = [float(v) for v in model.find("pose").text.split()]
            out[name] = (pose[0], pose[1], pose[5])
    return out


def _table_spawns() -> dict[str, tuple[float, ...]]:
    text = _SCRIPT.read_text()
    arm = text.split("intersection)", 1)[1].split(";;", 1)[0]
    robots = re.search(r'SC_ROBOTS="([^"]+)"', arm).group(1).split()
    out = {}
    for spec in robots:
        rid, x, y, yaw = spec.split(":")
        out[rid] = (float(x), float(y), float(yaw))
    return out


def test_world_spawns_equal_scenario_table():
    world, table = _world_spawns(), _table_spawns()
    assert world.keys() == table.keys() == {"robot_1", "robot_2", "robot_3", "robot_4"}
    for rid in world:
        assert world[rid] == pytest.approx(table[rid])


def test_scenario_table_spawns_equal_isaac_yaml():
    cfg = yaml.safe_load(_SCENARIO.read_text())
    isaac = {r["robot_id"]: (r["spawn"]["x"], r["spawn"]["y"], r["spawn"]["yaw_rad"]) for r in cfg["robots"]}
    table = _table_spawns()
    for rid, pose in isaac.items():
        assert table[rid] == pytest.approx(pose)


def test_world_marker_textures_follow_robot_ids():
    root = ET.parse(_WORLD).getroot()
    for model in root.iter("model"):
        name = model.get("name", "")
        if name.startswith("robot_"):
            albedo = model.find(".//albedo_map").text
            assert albedo.endswith(f"marker_{name.split('_')[1]}.png")


def test_scenario_table_goals_equal_isaac_yaml():
    arm = _SCRIPT.read_text().split("intersection)", 1)[1].split(";;", 1)[0]
    table = json.loads(re.search(r"SC_GOALS='([^']+)'", arm).group(1))
    cfg = yaml.safe_load(_SCENARIO.read_text())
    isaac = {r["robot_id"]: [r["goal"]["x"], r["goal"]["y"]] for r in cfg["robots"]}
    assert table.keys() == isaac.keys()
    for rid, goal in isaac.items():
        assert table[rid] == pytest.approx(goal)
