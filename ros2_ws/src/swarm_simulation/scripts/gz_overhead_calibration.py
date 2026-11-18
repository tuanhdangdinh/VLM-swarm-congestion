"""Generate an M1 calibration file for the Gazebo overhead camera (probe).

Gazebo counterpart of `isaac/vgu_sim/calibration.py`. The geometry differs
from Isaac: a Gazebo camera sensor looks along its link's +X axis with image
right = -Y and image down = -Z, and its intrinsics come from `horizontal_fov`
(square pixels, principal point at the image centre), not from apertures.

Usage:
    python3 gz_overhead_calibration.py OUT.yaml
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import yaml

# Must match ros2_ws/src/swarm_simulation/worlds/head_on_probe.sdf.
CAMERA_POSE_XYZ_RPY = (0.0, 0.0, 3.0, 0.0, math.pi / 2.0, math.pi / 2.0)
# Same field of view as the Isaac camera: 2 * atan(20.955 / (2 * 10.48)).
HORIZONTAL_FOV_RAD = 2.0 * math.atan(20.955 / (2.0 * 10.48))
IMAGE_WIDTH = 1280
IMAGE_HEIGHT = 960
# Marker plane height in the probe world (aruco_marker_link at z = 0.21 m).
MARKER_HEIGHT_M = 0.21

# Gazebo sensor axes (forward=+X, right=-Y, down=-Z) -> OpenCV camera axes.
_GZ_TO_CV = np.array([[0.0, -1.0, 0.0], [0.0, 0.0, -1.0], [1.0, 0.0, 0.0]])


def _rpy_to_matrix(roll: float, pitch: float, yaw: float) -> np.ndarray:
    """SDF fixed-axis RPY: R = Rz(yaw) @ Ry(pitch) @ Rx(roll)."""
    cr, sr = math.cos(roll), math.sin(roll)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)
    rx = np.array([[1, 0, 0], [0, cr, -sr], [0, sr, cr]])
    ry = np.array([[cp, 0, sp], [0, 1, 0], [-sp, 0, cp]])
    rz = np.array([[cy, -sy, 0], [sy, cy, 0], [0, 0, 1]])
    return rz @ ry @ rx


def camera_intrinsics(width: int, height: int, hfov_rad: float) -> np.ndarray:
    """Build the pinhole intrinsics Gazebo uses for a camera sensor.

    Args:
        width: Image width in pixels.
        height: Image height in pixels.
        hfov_rad: Horizontal field of view in radians.

    Returns:
        The 3x3 intrinsics matrix `K`.
    """
    f = width / (2.0 * math.tan(hfov_rad / 2.0))
    return np.array([[f, 0.0, width / 2.0], [0.0, f, height / 2.0], [0.0, 0.0, 1.0]])


def pixel_to_world_homography(
    pose_xyz_rpy: tuple[float, float, float, float, float, float],
    k: np.ndarray,
    plane_height_m: float,
) -> np.ndarray:
    """Compute the pixel-to-world homography for the plane `z = plane_height_m`.

    Args:
        pose_xyz_rpy: Camera sensor world pose as SDF `x y z roll pitch yaw`.
        k: Camera intrinsics.
        plane_height_m: Height of the target plane above the floor.

    Returns:
        3x3 matrix mapping pixel `(u, v, 1)` to world `(X, Y, 1)` on the plane.
    """
    x, y, z, roll, pitch, yaw = pose_xyz_rpy
    r_ws = _rpy_to_matrix(roll, pitch, yaw)
    m = k @ _GZ_TO_CV @ r_ws.T
    cam_center = np.array([x, y, z - plane_height_m])
    h_w2p = np.column_stack([m[:, 0], m[:, 1], -(m @ cam_center)])
    h_p2w = np.linalg.inv(h_w2p)
    return h_p2w / h_p2w[2, 2]


def build_calibration_dict() -> dict[str, object]:
    """Build the YAML mapping consumed by `swarm_perception.calibration`.

    Returns:
        Calibration mapping for the probe camera on the marker plane.
    """
    k = camera_intrinsics(IMAGE_WIDTH, IMAGE_HEIGHT, HORIZONTAL_FOV_RAD)
    h = pixel_to_world_homography(CAMERA_POSE_XYZ_RPY, k, MARKER_HEIGHT_M)
    return {
        "intrinsics": k.tolist(),
        "distortion": [0.0, 0.0, 0.0, 0.0, 0.0],
        "homography": h.tolist(),
        "image_size": [IMAGE_WIDTH, IMAGE_HEIGHT],
        "source_id": "gazebo_harmonic_probe",
        "created_at": 0.0,
        "plane_height_m": MARKER_HEIGHT_M,
    }


def main() -> None:
    out = Path(sys.argv[1])
    out.write_text(yaml.safe_dump(build_calibration_dict(), sort_keys=True))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
