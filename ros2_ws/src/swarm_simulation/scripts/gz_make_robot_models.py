"""Generate per-robot TurtleBot3 Burger models for the Gazebo probe (stage C).

The stock turtlebot3_gazebo model publishes unscoped cmd_vel/odom/scan/tf, so
two robots in one world collide on every topic. This copies the stock SDF once
per robot id and rewrites topics and frame ids onto the names the Isaac side
publishes (`/<id>/scan`, drive on `/<id>/cmd_vel_safe`). Lidar runs at 10 Hz
like Isaac's, with range noise zeroed. DiffDrive's drifting wheel odometry and
its TF go to unbridged `/<id>/wheel_odom` and `/<id>/wheel_tf`; an appended
OdometryPublisher reports the true world pose on `/<id>/world_odom`, which `gz_spawn_relative_odom.py`
re-expresses as Isaac's spawn-relative `/<id>/odom` and `<id>/odom` TF.
Exploratory only.

Usage (inside the probe container):
    python3 gz_make_robot_models.py <stock_model.sdf> <models_dir> robot_1 robot_2
"""
import sys
from pathlib import Path


def rewrite(sdf: str, rid: str) -> str:
    """Scope the stock burger SDF to one robot id.

    Args:
        sdf: Stock turtlebot3_burger model.sdf text.
        rid: Robot id, e.g. `robot_2`.

    Returns:
        The per-robot model SDF text.

    Raises:
        SystemExit: If a substituted string does not occur exactly once.
    """
    subs = [
        ('<model name="turtlebot3_burger">', f'<model name="gz_burger_{rid}">'),
        ("<topic>imu</topic>", f"<topic>/{rid}/imu</topic>"),
        ("<update_rate>5</update_rate>", "<update_rate>10</update_rate>"),
        # 1 cm range noise pushes barrier-face returns into the shared
        # forward_stop polygon when a robot runs 0.15 m off-centre in the
        # corridor. A Gazebo modelling choice only: Isaac's lidar noise is not
        # verified, so this does not claim equivalence with it.
        ("<stddev>0.01</stddev>", "<stddev>0.0</stddev>"),
        ("<topic>scan</topic>", f"<topic>/{rid}/scan</topic>"),
        ("<gz_frame_id>base_scan</gz_frame_id>", f"<gz_frame_id>{rid}/base_scan</gz_frame_id>"),
        ("<topic>cmd_vel</topic>", f"<topic>/{rid}/cmd_vel_safe</topic>"),
        # DiffDrive's wheel odometry drifts under wall contact (3.06 m reported
        # vs 0.36 m true), so neither its odom nor its TF reaches ROS.
        ("<odom_topic>odom</odom_topic>", f"<odom_topic>/{rid}/wheel_odom</odom_topic>"),
        ("<tf_topic>/tf</tf_topic>", f"<tf_topic>/{rid}/wheel_tf</tf_topic>"),
        ("<frame_id>odom</frame_id>", f"<frame_id>{rid}/odom</frame_id>"),
        ("<child_frame_id>base_footprint</child_frame_id>", f"<child_frame_id>{rid}/base_footprint</child_frame_id>"),
        ("<topic>joint_states</topic>", f"<topic>/{rid}/joint_states</topic>"),
    ]
    for old, new in subs:
        if sdf.count(old) != 1:
            raise SystemExit(f"expected exactly one {old!r} in stock SDF, found {sdf.count(old)}")
        sdf = sdf.replace(old, new)
    # OdometryPublisher always publishes a TF; it goes to an unbridged topic so
    # the relay stays the only writer of <id>/odom -> <id>/base_footprint.
    odom_pub = f"""
    <plugin filename="gz-sim-odometry-publisher-system" name="gz::sim::systems::OdometryPublisher">
      <odom_frame>{rid}/world</odom_frame>
      <robot_base_frame>{rid}/base_footprint</robot_base_frame>
      <odom_topic>/{rid}/world_odom</odom_topic>
      <tf_topic>/{rid}/world_tf</tf_topic>
      <odom_publish_frequency>30</odom_publish_frequency>
      <dimensions>2</dimensions>
    </plugin>
  </model>"""
    if sdf.count("</model>") != 1:
        raise SystemExit(f"expected one '</model>' in stock SDF, found {sdf.count('</model>')}")
    return sdf.replace("</model>", odom_pub)


def main() -> None:
    stock = Path(sys.argv[1]).read_text()
    out_root = Path(sys.argv[2])
    for rid in sys.argv[3:]:
        d = out_root / f"gz_burger_{rid}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "model.sdf").write_text(rewrite(stock, rid))
        (d / "model.config").write_text(
            f'<?xml version="1.0"?>\n<model>\n  <name>gz_burger_{rid}</name>\n'
            f"  <version>1.0</version>\n  <sdf version=\"1.8\">model.sdf</sdf>\n"
            f"  <description>TurtleBot3 Burger, topics scoped to /{rid} (probe).</description>\n</model>\n"
        )
        print(f"wrote {d}")


if __name__ == "__main__":
    main()
