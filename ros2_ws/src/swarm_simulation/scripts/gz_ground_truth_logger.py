#!/usr/bin/env python3
"""Log Gazebo ground-truth robot poses to JSONL and score final goal distance.

This record is for scoring only. It is independent of M1 (camera) and of the
DiffDrive wheel odometry, which drifts under wall contact (3.06 m reported vs
0.36 m true in the Gazebo probe).

Logging reads the world's dynamic pose stream through the `gz` CLI (no ROS)::

    python3 gz_ground_truth_logger.py log --out gt.jsonl \
        --topic /world/head_on_probe/dynamic_pose/info --robots robot_1,robot_2

Scoring is offline::

    python3 gz_ground_truth_logger.py score --log gt.jsonl \
        --config ros2_ws/log/probe/orchestrator_gz_mock.yaml --tolerance 0.25
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Iterable
from pathlib import Path

import yaml

DEFAULT_TOLERANCE_M = 0.25


def quaternion_to_yaw(qx: float, qy: float, qz: float, qw: float) -> float:
    """Return the world-frame heading (rad) of a quaternion."""
    return math.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))


def poses_from_transforms(
    transforms: Iterable[tuple[str, float, float, float, float, float, float]],
    robot_ids: Iterable[str],
) -> dict[str, tuple[float, float, float]]:
    """Pick the top-level robot model poses out of one Pose_V/TFMessage.

    Args:
        transforms: `(child_frame_id, x, y, qx, qy, qz, qw)` per entry. Gazebo
            names model entries by the bare model name; links are skipped.
        robot_ids: Model names to keep.

    Returns:
        Mapping robot_id -> `(x, y, yaw)` in world-frame meters/radians.
    """
    wanted = set(robot_ids)
    out: dict[str, tuple[float, float, float]] = {}
    for name, x, y, qx, qy, qz, qw in transforms:
        if name in wanted:
            out[name] = (x, y, quaternion_to_yaw(qx, qy, qz, qw))
    return out


def make_record(
    wall_time: float, sim_time: float | None, robot_id: str, pose: tuple[float, float, float]
) -> dict[str, object]:
    """Build one JSONL record."""
    x, y, yaw = pose
    return {
        "wall_time": round(wall_time, 3),
        "sim_time": None if sim_time is None else round(sim_time, 3),
        "robot_id": robot_id,
        "x": round(x, 4),
        "y": round(y, 4),
        "yaw": round(yaw, 4),
    }


def load_goals(config_path: Path) -> dict[str, tuple[float, float]]:
    """Read per-robot goals from an orchestrator config's `initial_tasks`."""
    data = yaml.safe_load(config_path.read_text())
    tasks = data.get("initial_tasks") or {}
    return {rid: (float(t["goal"][0]), float(t["goal"][1])) for rid, t in tasks.items()}


def final_poses(records: Iterable[dict]) -> dict[str, dict]:
    """Return the last record per robot (records are in file order)."""
    last: dict[str, dict] = {}
    for rec in records:
        last[rec["robot_id"]] = rec
    return last


def score(
    records: Iterable[dict],
    goals: dict[str, tuple[float, float]],
    tolerance_m: float = DEFAULT_TOLERANCE_M,
) -> dict[str, dict]:
    """Score each goal-holding robot by final ground-truth distance to goal.

    Returns:
        Mapping robot_id -> final pose, distance_m and arrived (distance <=
        tolerance). A robot with no record gets `arrived=False`, distance None.
    """
    last = final_poses(records)
    result: dict[str, dict] = {}
    for rid, (gx, gy) in sorted(goals.items()):
        rec = last.get(rid)
        if rec is None:
            result[rid] = {"goal": [gx, gy], "final": None, "distance_m": None, "arrived": False}
            continue
        dist = math.hypot(rec["x"] - gx, rec["y"] - gy)
        result[rid] = {
            "goal": [gx, gy],
            "final": {k: rec[k] for k in ("x", "y", "yaw", "wall_time", "sim_time")},
            "distance_m": round(dist, 3),
            "arrived": dist <= tolerance_m,
            "tolerance_m": tolerance_m,
        }
    return result


def read_jsonl(path: Path) -> list[dict]:
    """Read a JSONL file, skipping a truncated final line."""
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def parse_pose_v_json(
    line: str, robot_ids: Iterable[str]
) -> tuple[float | None, dict[str, tuple[float, float, float]]]:
    """Parse one `gz topic -e --json-output` line of a gz.msgs.Pose_V.

    Protobuf JSON omits zero-valued fields, so missing coordinates read as 0.
    Names are needed to tell robots apart; ros_gz_bridge's Pose_V->TFMessage
    conversion drops them (child_frame_id comes out empty), hence the CLI.

    Returns:
        `(sim_time, poses)` with sim_time from the message header (None if
        absent) and poses as in `poses_from_transforms`.
    """
    msg = json.loads(line)
    stamp = (msg.get("header") or {}).get("stamp")
    sim_time = None
    if stamp is not None:
        sim_time = float(stamp.get("sec", 0)) + float(stamp.get("nsec", 0)) * 1e-9
    transforms = []
    for p in msg.get("pose", []):
        pos = p.get("position") or {}
        ori = p.get("orientation") or {}
        transforms.append(
            (
                p.get("name", ""),
                float(pos.get("x", 0.0)),
                float(pos.get("y", 0.0)),
                float(ori.get("x", 0.0)),
                float(ori.get("y", 0.0)),
                float(ori.get("z", 0.0)),
                float(ori.get("w", 0.0)),
            )
        )
    return sim_time, poses_from_transforms(transforms, robot_ids)


def _run_logger(args: argparse.Namespace) -> None:
    import subprocess

    robots = [r for r in args.robots.split(",") if r]
    proc = subprocess.Popen(
        ["gz", "topic", "-e", "-t", args.topic, "--json-output"],
        stdout=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    period = 1.0 / args.rate
    t_end = time.monotonic() + args.duration if args.duration > 0 else math.inf
    next_tick = time.monotonic()
    try:
        with open(args.out, "a", buffering=1) as out:
            for line in proc.stdout:
                now_mono = time.monotonic()
                if now_mono >= t_end:
                    break
                if now_mono < next_tick or not line.startswith("{"):
                    continue
                sim_time, poses = parse_pose_v_json(line, robots)
                if not poses:
                    continue
                next_tick = max(next_tick + period, now_mono)
                now = time.time()
                for rid in robots:
                    if rid in poses:
                        out.write(json.dumps(make_record(now, sim_time, rid, poses[rid])) + "\n")
    except KeyboardInterrupt:
        pass
    finally:
        proc.terminate()


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point (`log` or `score`)."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    lg = sub.add_parser("log")
    lg.add_argument("--out", required=True)
    lg.add_argument("--topic", default="/world/head_on_probe/dynamic_pose/info")
    lg.add_argument("--robots", default="robot_1,robot_2")
    lg.add_argument("--rate", type=float, default=5.0, help="wall-time Hz")
    lg.add_argument("--duration", type=float, default=0.0, help="wall seconds; 0 = until Ctrl-C")
    sc = sub.add_parser("score")
    sc.add_argument("--log", required=True)
    sc.add_argument("--config", required=True, help="orchestrator yaml with initial_tasks goals")
    sc.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE_M)
    args = p.parse_args(argv)
    if args.cmd == "log":
        _run_logger(args)
        return 0
    result = score(read_jsonl(Path(args.log)), load_goals(Path(args.config)), args.tolerance)
    json.dump(result, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
