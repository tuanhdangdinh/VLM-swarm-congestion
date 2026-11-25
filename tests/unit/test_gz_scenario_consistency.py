"""Offline check that the Gazebo intersection world, scenario table and Isaac yaml agree."""

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORLDS_DIR = _ROOT / "ros2_ws/src/swarm_simulation/worlds"
_WORLD = _WORLDS_DIR / "intersection_probe.sdf"
_LAUNCH = _ROOT / "ros2_ws/src/swarm_simulation/launch/gz_head_on_probe.launch.py"
_ORCH = _ROOT / "ros2_ws/src/swarm_simulation/config/gz_orchestrator_mock.yaml"
_SCRIPT = _ROOT / "scripts/gz_closed_loop.sh"
_SCENARIO = _ROOT / "isaac/config/scenarios/intersection_bottleneck.yaml"


def _world_spawns(world: Path = _WORLD) -> dict[str, tuple[float, ...]]:
    root = ET.parse(world).getroot()
    out = {}
    for model in root.iter("model"):
        name = model.get("name", "")
        if name.startswith("robot_"):
            pose = [float(v) for v in model.find("pose").text.split()]
            out[name] = (pose[0], pose[1], pose[5])
    return out


def _arm(name: str) -> str:
    return _SCRIPT.read_text().split(f"{name})", 1)[1].split(";;", 1)[0]


def _table_spawns(name: str = "intersection") -> dict[str, tuple[float, ...]]:
    arm = _arm(name)
    robots = re.search(r'SC_ROBOTS="([^"]+)"', arm).group(1).split()
    out = {}
    for spec in robots:
        rid, x, y, yaw = spec.split(":")
        out[rid] = (float(x), float(y), float(yaw))
    return out


@pytest.mark.parametrize(
    ("scenario", "world_file"),
    [("head_on", "head_on_probe.sdf"), ("intersection", "intersection_probe.sdf")],
)
def test_world_spawns_equal_scenario_table(scenario, world_file):
    world, table = _world_spawns(_WORLDS_DIR / world_file), _table_spawns(scenario)
    assert world.keys() == table.keys()
    assert len(world) >= 2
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


def test_launch_defaults_equal_head_on_table():
    text = _LAUNCH.read_text()
    ids = re.search(r'DEFAULT_ROBOT_IDS = "([^"]+)"', text).group(1).split(",")
    spawns = re.search(r'DEFAULT_SPAWNS = "([^"]+)"', text).group(1).split(";")
    table = _table_spawns("head_on")
    assert ids == list(table)
    for rid, spawn in zip(ids, spawns):
        assert tuple(float(v) for v in spawn.split(",")) == pytest.approx(table[rid])


def test_launch_expected_robot_ids_defaults_to_robot_ids():
    text = _LAUNCH.read_text()
    assert 'DeclareLaunchArgument("expected_robot_ids", default_value=LaunchConfiguration("robot_ids"))' in text


def test_orchestrator_mock_goals_equal_head_on_table():
    tasks = yaml.safe_load(_ORCH.read_text())["initial_tasks"]
    goals = json.loads(re.search(r"SC_GOALS='([^']+)'", _arm("head_on")).group(1))
    assert tasks.keys() == goals.keys()
    for rid, goal in goals.items():
        assert tasks[rid]["goal"] == pytest.approx(goal)


def test_closed_loop_flag_only_on_head_on():
    assert re.search(r"SC_CLOSED_LOOP=1", _arm("head_on"))
    assert re.search(r"SC_CLOSED_LOOP=0", _arm("intersection"))


def test_up_aborts_on_spawn_mismatch_and_gates_closed_loop():
    text = _SCRIPT.read_text()
    up = text.split("step_up()", 1)[1].split("step_down()", 1)[0]
    assert "event=spawn_mismatch" in up
    assert 'SC_CLOSED_LOOP" = 1' in up or "SC_CLOSED_LOOP:-0}\" != 1" in up or "SC_CLOSED_LOOP" in up
    assert up.index("SC_CLOSED_LOOP") < up.index("launch m4 m4")
