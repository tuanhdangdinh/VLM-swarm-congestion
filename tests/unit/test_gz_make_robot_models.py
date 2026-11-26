"""Offline tests for the Gazebo per-robot model generator's SDF rewrite."""

import importlib.util
from pathlib import Path

_SIM = Path(__file__).resolve().parents[2] / "ros2_ws" / "src" / "swarm_simulation"
_spec = importlib.util.spec_from_file_location(
    "gz_make_robot_models", _SIM / "scripts" / "gz_make_robot_models.py"
)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

# Minimal stand-in for turtlebot3_gazebo's burger model.sdf: every string the
# generator substitutes appears exactly once, in the stock layout.
STOCK_SDF = """<?xml version="1.0" ?>
<sdf version="1.8">
  <model name="turtlebot3_burger">
    <link name="base_link">
      <sensor name="tb3_imu" type="imu">
        <update_rate>200</update_rate>
        <topic>imu</topic>
        <imu>
          <angular_velocity>
            <x><noise type="gaussian"><stddev>2e-4</stddev></noise></x>
          </angular_velocity>
          <linear_acceleration>
            <x><noise type="gaussian"><stddev>1.7e-2</stddev></noise></x>
          </linear_acceleration>
        </imu>
      </sensor>
    </link>
    <link name="base_scan">
      <sensor name="hls_lfcd_lds" type="gpu_lidar">
        <update_rate>5</update_rate>
        <topic>scan</topic>
        <gz_frame_id>base_scan</gz_frame_id>
        <lidar>
          <noise>
            <type>gaussian</type>
            <mean>0.0</mean>
            <stddev>0.01</stddev>
          </noise>
        </lidar>
      </sensor>
    </link>
    <plugin filename="gz-sim-diff-drive-system" name="gz::sim::systems::DiffDrive">
      <left_joint>wheel_left_joint</left_joint>
      <right_joint>wheel_right_joint</right_joint>
      <topic>cmd_vel</topic>
      <odom_topic>odom</odom_topic>
      <frame_id>odom</frame_id>
      <child_frame_id>base_footprint</child_frame_id>
      <odom_publisher_frequency>30</odom_publisher_frequency>
      <tf_topic>/tf</tf_topic>
    </plugin>
    <plugin filename="gz-sim-joint-state-publisher-system"
            name="gz::sim::systems::JointStatePublisher">
      <topic>joint_states</topic>
    </plugin>
  </model>
</sdf>
"""


def _plugin_block(sdf: str, name: str) -> str:
    start = sdf.index(f'name="{name}"')
    return sdf[start : sdf.index("</plugin>", start)]


def test_rewrite_appends_exactly_one_odometry_publisher():
    out = gen.rewrite(STOCK_SDF, "robot_2")
    assert out.count("gz::sim::systems::OdometryPublisher") == 1


def test_rewrite_odometry_publisher_publishes_world_odom():
    out = gen.rewrite(STOCK_SDF, "robot_2")
    block = _plugin_block(out, "gz::sim::systems::OdometryPublisher")
    assert "<odom_topic>/robot_2/world_odom</odom_topic>" in block


def test_rewrite_diff_drive_odom_goes_to_wheel_odom():
    out = gen.rewrite(STOCK_SDF, "robot_2")
    block = _plugin_block(out, "gz::sim::systems::DiffDrive")
    assert "<odom_topic>/robot_2/wheel_odom</odom_topic>" in block


def test_rewrite_leaves_no_bridged_tf_topic():
    out = gen.rewrite(STOCK_SDF, "robot_2")
    assert "<tf_topic>/robot_2/tf</tf_topic>" not in out
    assert "<tf_topic>/tf</tf_topic>" not in out


def test_rewrite_odometry_publisher_tf_goes_to_unbridged_world_tf():
    out = gen.rewrite(STOCK_SDF, "robot_2")
    block = _plugin_block(out, "gz::sim::systems::OdometryPublisher")
    assert "<tf_topic>/robot_2/world_tf</tf_topic>" in block


def test_rewrite_zeroes_lidar_range_noise():
    out = gen.rewrite(STOCK_SDF, "robot_2")
    assert "<stddev>0.01</stddev>" not in out
    assert "<lidar>\n          <noise>\n            <type>gaussian</type>\n            <mean>0.0</mean>\n            <stddev>0.0</stddev>" in out


def test_rewrite_keeps_imu_noise():
    out = gen.rewrite(STOCK_SDF, "robot_2")
    assert "<stddev>2e-4</stddev>" in out
    assert "<stddev>1.7e-2</stddev>" in out
