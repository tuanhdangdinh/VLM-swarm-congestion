"""Gazebo Harmonic probe (stage B): headless world, camera bridge, stock M1.

Exploratory only (docs/superpowers/plans/2026-11-19-gazebo-harmonic-probe.md).
The perception_node below is the stock `swarm_perception` executable with the
parameter block copied from `swarm_perception/launch/perception.launch.py`;
the only change is `calibration_path`, because that launch hardcodes the Isaac
calibration file and offers no argument to override it.
"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, ExecuteProcess, SetEnvironmentVariable
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node


def generate_launch_description():
    sim_share = get_package_share_directory("swarm_simulation")
    tb3_models = os.path.join(get_package_share_directory("turtlebot3_gazebo"), "models")
    resource_path = os.pathsep.join(
        p
        for p in (
            os.path.join(sim_share, "models"),
            tb3_models,
            os.environ.get("GZ_SIM_RESOURCE_PATH", ""),
        )
        if p
    )

    world = LaunchConfiguration("world")
    calibration = LaunchConfiguration("calibration_path")

    return LaunchDescription(
        [
            DeclareLaunchArgument(
                "world",
                default_value=PathJoinSubstitution([sim_share, "worlds", "head_on_probe.sdf"]),
                description="SDF world to run headless.",
            ),
            DeclareLaunchArgument(
                "calibration_path",
                default_value=PathJoinSubstitution(
                    [sim_share, "config", "gz_head_on_probe_calibration.yaml"]
                ),
                description="M1 calibration matching the Gazebo overhead camera.",
            ),
            DeclareLaunchArgument("use_perception", default_value="true"),
            DeclareLaunchArgument("expected_robot_ids", default_value="robot_1,robot_2"),
            SetEnvironmentVariable("GZ_SIM_RESOURCE_PATH", resource_path),
            ExecuteProcess(
                cmd=["gz", "sim", "-s", "-r", "-v", "2", world],
                output="screen",
            ),
            Node(
                package="ros_gz_bridge",
                executable="parameter_bridge",
                name="gz_clock_bridge",
                arguments=[
                    "/clock@rosgraph_msgs/msg/Clock[gz.msgs.Clock",
                    "/camera/camera_info@sensor_msgs/msg/CameraInfo[gz.msgs.CameraInfo",
                ],
                output="screen",
            ),
            Node(
                package="ros_gz_image",
                executable="image_bridge",
                name="gz_camera_bridge",
                arguments=["/camera/image_raw"],
                output="screen",
            ),
            Node(
                package="swarm_perception",
                executable="perception_node",
                name="perception_node",
                output="screen",
                condition=IfCondition(LaunchConfiguration("use_perception")),
                parameters=[
                    {
                        "calibration_path": calibration,
                        "image_topic": "/camera/image_raw",
                        "marker_dictionary": "DICT_4X4_50",
                        "stopped_threshold_mps": 0.01,
                        "slow_threshold_mps": 0.05,
                        "stale_after_sec": 1.15,
                        "velocity_alpha": 0.15,
                        "clock_reset_threshold_sec": 1.0,
                        "expected_robot_ids": LaunchConfiguration("expected_robot_ids"),
                    }
                ],
            ),
        ]
    )
