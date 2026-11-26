#!/usr/bin/env python3
"""Run the Isaac cmd_vel watchdog for an arbitrary robot id list (Gazebo probe).

`isaac.vgu_sim.cmd_vel_watchdog_node.main` hardcodes robot_1 and robot_2. This
calls the same `spin_in_thread` with ids from the command line, so robots 3
and 4 get a `/<id>/cmd_vel -> /<id>/cmd_vel_safe` relay too; without it their
Nav2 command never reaches the Gazebo drive and they stay still.

Usage: gz_cmd_vel_watchdog.py robot_1,robot_2,robot_3,robot_4
"""
import sys
import time

import rclpy

from isaac.vgu_sim.cmd_vel_watchdog_node import spin_in_thread
from isaac.vgu_sim.config import RobotAssetConfig


def main(robot_ids: list[str]) -> None:
    """Spin one watchdog per robot id plus the safety-hold listener."""
    executor, _nodes = spin_in_thread(robot_ids, RobotAssetConfig().command_timeout_sec)
    try:
        while rclpy.ok():
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        executor.shutdown()
        rclpy.try_shutdown()


if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1]:
        sys.exit("usage: gz_cmd_vel_watchdog.py robot_1,robot_2,...")
    main([r for r in sys.argv[1].split(",") if r])
