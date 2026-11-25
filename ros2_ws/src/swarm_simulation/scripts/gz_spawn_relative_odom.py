#!/usr/bin/env python3
"""Relay Gazebo world-pose odometry as spawn-relative odometry and TF.

M4 assumes Isaac's `IsaacComputeOdometry` convention: each robot's odom frame
has its origin at the spawn pose and odom yaw 0 is the spawn heading, with no
drift. Gazebo's DiffDrive wheel odometry drifts under wall contact, and
OdometryPublisher reports the model's WORLD pose; its `xyz_offset`/`rpy_offset`
are body-fixed (`pose = worldPose * offset`), so they cannot re-express that
pose in the spawn frame. This node does that re-expression.

Subscribes `/<robot_id>/world_odom` (nav_msgs/Odometry, world frame) and
publishes `/<robot_id>/odom` plus the matching `<robot_id>/odom ->
<robot_id>/base_footprint` transform on `/tf`. Nav2's static `map ->
<robot_id>/odom` at the spawn pose closes the chain back to world.

Usage (inside the probe container)::

    python3 gz_spawn_relative_odom.py --ros-args -p robot_id:=robot_2 \
        -p spawn_x:=1.5 -p spawn_y:=0.0 -p spawn_yaw:=3.141592653589793
"""

from __future__ import annotations

import math
import sys


def wrap_angle(angle: float) -> float:
    """Wrap an angle in radians to (-pi, pi]."""
    wrapped = math.atan2(math.sin(angle), math.cos(angle))
    # atan2 can return exactly -pi; the contract is a half-open interval.
    return math.pi if wrapped <= -math.pi else wrapped


def world_to_spawn_frame(
    world: tuple[float, float, float], spawn: tuple[float, float, float]
) -> tuple[float, float, float]:
    """Express a world-frame planar pose in a robot's spawn (odom) frame.

    Args:
        world: Robot pose `(x, y, yaw)` in world meters/radians.
        spawn: Spawn pose `(x, y, yaw)` in world meters/radians; it is the
            odom frame's origin and its yaw is odom yaw 0.

    Returns:
        Pose `(x, y, yaw)` in the spawn frame, yaw wrapped to (-pi, pi].
    """
    wx, wy, wyaw = world
    sx, sy, syaw = spawn
    dx, dy = wx - sx, wy - sy
    c, s = math.cos(syaw), math.sin(syaw)
    return (c * dx + s * dy, -s * dx + c * dy, wrap_angle(wyaw - syaw))


def spawn_mismatch(
    world: tuple[float, float, float],
    spawn: tuple[float, float, float],
    pos_tol_m: float = 0.05,
    yaw_tol_rad: float = 0.05,
) -> bool:
    """Return True if a world pose is off the configured spawn pose.

    Args:
        world: Observed world pose `(x, y, yaw)` in meters/radians.
        spawn: Configured spawn pose `(x, y, yaw)` in meters/radians.
        pos_tol_m: Largest allowed planar distance.
        yaw_tol_rad: Largest allowed heading difference, measured across the +/-pi wrap.

    Returns:
        True if the position or heading differs by more than its tolerance.
    """
    dist = math.hypot(world[0] - spawn[0], world[1] - spawn[1])
    return dist > pos_tol_m or abs(wrap_angle(world[2] - spawn[2])) > yaw_tol_rad


def yaw_to_quaternion(yaw: float) -> tuple[float, float, float, float]:
    """Return `(x, y, z, w)` for a rotation of `yaw` radians about +z."""
    return (0.0, 0.0, math.sin(yaw / 2.0), math.cos(yaw / 2.0))


def quaternion_to_yaw(qx: float, qy: float, qz: float, qw: float) -> float:
    """Return the heading (rad) of a quaternion."""
    return math.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))


def main(argv: list[str] | None = None) -> int:
    """Run the relay node until shutdown."""
    import rclpy
    from geometry_msgs.msg import TransformStamped
    from nav_msgs.msg import Odometry
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from tf2_ros import TransformBroadcaster

    class SpawnRelativeOdom(Node):
        def __init__(self) -> None:
            super().__init__("gz_spawn_relative_odom")
            rid = self.declare_parameter("robot_id", "").value
            if not rid:
                raise SystemExit("robot_id parameter is required")
            self._spawn = (
                float(self.declare_parameter("spawn_x", 0.0).value),
                float(self.declare_parameter("spawn_y", 0.0).value),
                float(self.declare_parameter("spawn_yaw", 0.0).value),
            )
            self._frame = f"{rid}/odom"
            self._child = f"{rid}/base_footprint"
            self._pub = self.create_publisher(Odometry, f"/{rid}/odom", 10)
            self._tf = TransformBroadcaster(self)
            self._rid = rid
            self._checked_spawn = False
            self.create_subscription(
                Odometry, f"/{rid}/world_odom", self._on_world_odom, qos_profile_sensor_data
            )
            self.get_logger().info(
                f"event=relay_start robot_id={rid} spawn={self._spawn} "
                f"in=/{rid}/world_odom out=/{rid}/odom"
            )

        def _on_world_odom(self, msg: Odometry) -> None:
            p = msg.pose.pose.position
            q = msg.pose.pose.orientation
            world = (p.x, p.y, quaternion_to_yaw(q.x, q.y, q.z, q.w))
            if not self._checked_spawn:
                self._checked_spawn = True
                # The spawn parameters must equal the world SDF's spawn pose and
                # Nav2's static map -> odom; a mismatch would otherwise only show
                # up as a silent constant offset.
                if spawn_mismatch(world, self._spawn):
                    self.get_logger().error(
                        f"event=spawn_mismatch robot_id={self._rid} "
                        f"configured_spawn={self._spawn} "
                        f"observed_world_pose=({world[0]:.4f}, {world[1]:.4f}, {world[2]:.4f})"
                    )
            x, y, yaw = world_to_spawn_frame(world, self._spawn)
            qx, qy, qz, qw = yaw_to_quaternion(yaw)

            out = Odometry()
            out.header.stamp = msg.header.stamp
            out.header.frame_id = self._frame
            out.child_frame_id = self._child
            out.pose.pose.position.x = x
            out.pose.pose.position.y = y
            out.pose.pose.orientation.x = qx
            out.pose.pose.orientation.y = qy
            out.pose.pose.orientation.z = qz
            out.pose.pose.orientation.w = qw
            # Covariance is copied unrotated; fine while OdometryPublisher's is all zeros.
            out.pose.covariance = msg.pose.covariance
            # Twist is body-frame, so it is the same in world and spawn frames.
            out.twist = msg.twist
            self._pub.publish(out)

            tf = TransformStamped()
            tf.header.stamp = msg.header.stamp
            tf.header.frame_id = self._frame
            tf.child_frame_id = self._child
            tf.transform.translation.x = x
            tf.transform.translation.y = y
            tf.transform.rotation.x = qx
            tf.transform.rotation.y = qy
            tf.transform.rotation.z = qz
            tf.transform.rotation.w = qw
            self._tf.sendTransform(tf)

    rclpy.init(args=argv)
    node = SpawnRelativeOdom()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
