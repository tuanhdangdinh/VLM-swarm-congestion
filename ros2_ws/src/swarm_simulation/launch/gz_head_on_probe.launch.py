"""Gazebo Harmonic probe (stages B-D): headless world, bridges, stock M1, watchdog.

Stage C/D additions: per-robot bridges onto the Isaac topic names (scan,
cmd_vel_safe as plain Twist), the static base_footprint->base_link->base_scan
edges Isaac publishes, and the unchanged Isaac cmd_vel watchdog (/<id>/cmd_vel
-> /<id>/cmd_vel_safe, gated by /safety/holds).

Odometry: the bridge carries OdometryPublisher's true WORLD pose on
/<id>/world_odom, and one `gz_spawn_relative_odom.py` relay per robot turns it
into Isaac's spawn-relative /<id>/odom and the <id>/odom TF on /tf. Robot ids
and spawn poses are launch arguments (`robot_ids:=robot_1,robot_2`,
`spawns:="-1.5,0,0;1.5,0,3.14159..."`) and must match the world's spawn poses
and Nav2's static map -> <id>/odom.

Exploratory only (docs/superpowers/plans/2026-11-19-gazebo-harmonic-probe.md).
The perception_node below is the stock `swarm_perception` executable with the
parameter block copied from `swarm_perception/launch/perception.launch.py`;
the only change is `calibration_path`, because that launch hardcodes the Isaac
calibration file and offers no argument to override it.
"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import (
    DeclareLaunchArgument,
    ExecuteProcess,
    OpaqueFunction,
    SetEnvironmentVariable,
)
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node


DEFAULT_ROBOT_IDS = "robot_1,robot_2"
DEFAULT_SPAWNS = "-1.5,0,0;1.5,0,3.141592653589793"
RELAY_SCRIPT = "ros2_ws/src/swarm_simulation/scripts/gz_spawn_relative_odom.py"
WATCHDOG_SCRIPT = "ros2_ws/src/swarm_simulation/scripts/gz_cmd_vel_watchdog.py"


def parse_spawns(robot_ids: str, spawns: str) -> dict[str, tuple[float, float, float]]:
    """Pair `robot_ids` ("a,b") with `spawns` ("x,y,yaw;x,y,yaw") in order.

    Raises:
        ValueError: If the counts differ or a spawn is not three numbers.
    """
    ids = [r.strip() for r in robot_ids.split(",") if r.strip()]
    poses = [p for p in spawns.split(";") if p.strip()]
    if len(ids) != len(poses):
        raise ValueError(f"{len(ids)} robot_ids but {len(poses)} spawns")
    out = {}
    for rid, pose in zip(ids, poses, strict=True):
        vals = [float(v) for v in pose.split(",")]
        if len(vals) != 3:
            raise ValueError(f"spawn for {rid} must be x,y,yaw, got {pose!r}")
        out[rid] = (vals[0], vals[1], vals[2])
    return out


def _robot_nodes(rid: str, spawn: tuple[float, float, float]) -> list:
    sx, sy, syaw = spawn
    return [
        Node(
            package="ros_gz_bridge",
            executable="parameter_bridge",
            name=f"gz_bridge_{rid}",
            arguments=[
                f"/{rid}/scan@sensor_msgs/msg/LaserScan[gz.msgs.LaserScan",
                f"/{rid}/world_odom@nav_msgs/msg/Odometry[gz.msgs.Odometry",
                f"/{rid}/cmd_vel_safe@geometry_msgs/msg/Twist]gz.msgs.Twist",
            ],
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
        ExecuteProcess(
            # repr(float) keeps "0" from reaching rclpy as an integer parameter.
            cmd=[
                "python3", RELAY_SCRIPT, "--ros-args",
                "-r", f"__node:=gz_spawn_relative_odom_{rid}",
                "-p", f"robot_id:={rid}",
                "-p", f"spawn_x:={sx!r}",
                "-p", f"spawn_y:={sy!r}",
                "-p", f"spawn_yaw:={syaw!r}",
                "-p", "use_sim_time:=true",
            ],
            cwd="/ws",
            output="screen",
        ),
    ]


def _all_robot_nodes(context) -> list:
    spawns = parse_spawns(
        LaunchConfiguration("robot_ids").perform(context),
        LaunchConfiguration("spawns").perform(context),
    )
    return [n for rid, spawn in spawns.items() for n in _robot_nodes(rid, spawn)]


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
            DeclareLaunchArgument("expected_robot_ids", default_value=LaunchConfiguration("robot_ids")),
            DeclareLaunchArgument(
                "robot_ids",
                default_value=DEFAULT_ROBOT_IDS,
                description="Comma-separated robot ids with models in the world.",
            ),
            DeclareLaunchArgument(
                "spawns",
                default_value=DEFAULT_SPAWNS,
                description="Per-robot world spawn x,y,yaw, ';'-separated, in robot_ids order.",
            ),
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
            OpaqueFunction(function=_all_robot_nodes),
            ExecuteProcess(
                cmd=["python3", WATCHDOG_SCRIPT, LaunchConfiguration("robot_ids")],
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
