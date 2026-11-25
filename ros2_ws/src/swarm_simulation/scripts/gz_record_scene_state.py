#!/usr/bin/env python3
"""Record /perception/status and /perception/scene_state to JSONL.

Usage: gz_record_scene_state.py <seconds> <out.jsonl>
"""

import json
import sys
import time

import rclpy
from std_msgs.msg import String


def main() -> None:
    """Subscribe to the M1 topics and write one JSON row per message."""
    duration = float(sys.argv[1])
    rclpy.init()
    node = rclpy.create_node("gz_scene_state_recorder")
    with open(sys.argv[2], "w") as out:

        def make_cb(topic: str):
            def cb(msg: String) -> None:
                row = {"t": time.time(), "topic": topic, "data": json.loads(msg.data)}
                out.write(json.dumps(row) + "\n")
                out.flush()

            return cb

        node.create_subscription(String, "/perception/status", make_cb("status"), 100)
        node.create_subscription(String, "/perception/scene_state", make_cb("scene"), 100)
        start = time.time()
        while time.time() - start < duration:
            rclpy.spin_once(node, timeout_sec=0.5)
    node.destroy_node()
    rclpy.shutdown()


if __name__ == "__main__":
    main()
