"""Generate per-robot TurtleBot3 Burger models for the Gazebo probe (stage C).

The stock turtlebot3_gazebo model publishes unscoped cmd_vel/odom/scan/tf, so
two robots in one world collide on every topic. This copies the stock SDF once
per robot id and rewrites topics and frame ids onto the names the Isaac side
publishes (`/<id>/scan`, `/<id>/odom`, `<id>/odom` -> `<id>/base_footprint`,
drive on `/<id>/cmd_vel_safe`). Lidar runs at 10 Hz like Isaac's.
Exploratory only.

Usage (inside the probe container):
    python3 gz_make_robot_models.py <stock_model.sdf> <models_dir> robot_1 robot_2
"""
import sys
from pathlib import Path


def rewrite(sdf: str, rid: str) -> str:
    subs = [
        ('<model name="turtlebot3_burger">', f'<model name="gz_burger_{rid}">'),
        ("<topic>imu</topic>", f"<topic>/{rid}/imu</topic>"),
        ("<update_rate>5</update_rate>", "<update_rate>10</update_rate>"),
        ("<topic>scan</topic>", f"<topic>/{rid}/scan</topic>"),
        ("<gz_frame_id>base_scan</gz_frame_id>", f"<gz_frame_id>{rid}/base_scan</gz_frame_id>"),
        ("<topic>cmd_vel</topic>", f"<topic>/{rid}/cmd_vel_safe</topic>"),
        ("<odom_topic>odom</odom_topic>", f"<odom_topic>/{rid}/odom</odom_topic>\n      <tf_topic>/{rid}/tf</tf_topic>"),
        ("<frame_id>odom</frame_id>", f"<frame_id>{rid}/odom</frame_id>"),
        ("<child_frame_id>base_footprint</child_frame_id>", f"<child_frame_id>{rid}/base_footprint</child_frame_id>"),
        ("<topic>joint_states</topic>", f"<topic>/{rid}/joint_states</topic>"),
    ]
    for old, new in subs:
        if sdf.count(old) != 1:
            raise SystemExit(f"expected exactly one {old!r} in stock SDF, found {sdf.count(old)}")
        sdf = sdf.replace(old, new)
    return sdf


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
