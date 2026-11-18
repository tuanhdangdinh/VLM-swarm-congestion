"""Gazebo Harmonic probe (stages B-D): headless world, bridges, stock M1, watchdog.

Stage C/D additions: per-robot bridges onto the Isaac topic names (scan, odom,
cmd_vel_safe as plain Twist, DiffDrive odom TF merged into the one global /tf),
the static base_footprint->base_link->base_scan edges Isaac publishes, and the
unchanged Isaac cmd_vel watchdog (/<id>/cmd_vel -> /<id>/cmd_vel_safe, gated by
/safety/holds).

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


ROBOT_IDS = ("robot_1", "robot_2")


def _robot_nodes(rid: str) -> list:
    return [
        Node(
            package="ros_gz_bridge",
            executable="parameter_bridge",
            name=f"gz_bridge_{rid}",
            arguments=[
                f"/{rid}/scan@sensor_msgs/msg/LaserScan[gz.msgs.LaserScan",
                f"/{rid}/odom@nav_msgs/msg/Odometry[gz.msgs.Odometry",
                f"/{rid}/tf@tf2_msgs/msg/TFMessage[gz.msgs.Pose_V",
                f"/{rid}/cmd_vel_safe@geometry_msgs/msg/Twist]gz.msgs.Twist",
            ],
            remappings=[(f"/{rid}/tf", "/tf")],
            parameters=[{"use_sim_time": True}],
            output="screen",
        ),
        Node(
            package="tf2_ros",
            executable="static_transform_publisher",
            name=f"{rid}_footprint_to_base_link",
            arguments=["--z", "0.010", "--frame-id", f"{rid}/base_footprint",
                       "--child-frame-id", f"{rid}/base_link"],
            parameters=[{"use_sim_time": True}],
        ),
        Node(
            package="tf2_ros",
            executable="static_transform_publisher",
            name=f"{rid}_base_link_to_base_scan",
            arguments=["--x", "-0.032", "--z", "0.172", "--frame-id", f"{rid}/base_link",
                       "--child-frame-id", f"{rid}/base_scan"],
            parameters=[{"use_sim_time": True}],
        ),
    ]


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
            DeclareLaunchArgument("use_watchdog", default_value="true"),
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
            *[n for rid in ROBOT_IDS for n in _robot_nodes(rid)],
            ExecuteProcess(
                cmd=["python3", "-m", "isaac.vgu_sim.cmd_vel_watchdog_node"],
                cwd="/ws",
                additional_env={"PYTHONPATH": "/ws:" + os.environ.get("PYTHONPATH", "")},
                output="screen",
                condition=IfCondition(LaunchConfiguration("use_watchdog")),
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
