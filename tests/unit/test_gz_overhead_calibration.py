"""Check the Gazebo probe calibration against an independent pinhole projection.

The generator builds its homography from SDF RPY angles; these tests instead
write the overhead camera's axes down directly (Gazebo camera: forward = +X,
image right = -Y, image down = -Z; here forward = world -Z, image right =
world +X, image down = world -Y) and project known world points, including
off-axis ones where a y-sign error would show.
"""

import importlib.util
import math
import re
from pathlib import Path

import numpy as np
import pytest
import yaml

_SIM = Path(__file__).resolve().parents[2] / "ros2_ws" / "src" / "swarm_simulation"
_spec = importlib.util.spec_from_file_location(
    "gz_overhead_calibration", _SIM / "scripts" / "gz_overhead_calibration.py"
)
gz_cal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gz_cal)

_CAM_Z = 3.0
_FORWARD = np.array([0.0, 0.0, -1.0])
_RIGHT = np.array([1.0, 0.0, 0.0])
_DOWN = np.array([0.0, -1.0, 0.0])
_OFF_AXIS_POINTS = [
    (1.5, 1.0),
    (-1.0, -1.5),
    (2.5, 0.0),
    (2.42, -0.04),
    (-2.36, -2.01),
    (2.6, 1.9),
    (-2.6, 1.9),
    (2.6, -1.9),
    (-2.6, -1.9),
]


def _project(x: float, y: float, z: float) -> tuple[float, float]:
    f = gz_cal.IMAGE_WIDTH / (2.0 * math.tan(gz_cal.HORIZONTAL_FOV_RAD / 2.0))
    d = np.array([x, y, z - _CAM_Z])
    depth = d @ _FORWARD
    u = gz_cal.IMAGE_WIDTH / 2.0 + f * (d @ _RIGHT) / depth
    v = gz_cal.IMAGE_HEIGHT / 2.0 + f * (d @ _DOWN) / depth
    return u, v


def _apply(h: np.ndarray, u: float, v: float) -> tuple[float, float]:
    w = h @ np.array([u, v, 1.0])
    return w[0] / w[2], w[1] / w[2]


@pytest.mark.parametrize("point", _OFF_AXIS_POINTS)
def test_homography_inverts_pinhole_projection_off_axis(point):
    cal = gz_cal.build_calibration_dict()
    h = np.array(cal["homography"])
    u, v = _project(point[0], point[1], gz_cal.MARKER_HEIGHT_M)
    assert 0.0 <= u < gz_cal.IMAGE_WIDTH and 0.0 <= v < gz_cal.IMAGE_HEIGHT
    assert _apply(h, u, v) == pytest.approx(point, abs=1e-9)


def test_image_axes_map_to_world_x_right_and_y_up():
    h = np.array(gz_cal.build_calibration_dict()["homography"])
    x0, y0 = _apply(h, 640.0, 480.0)
    x_right, _ = _apply(h, 740.0, 480.0)
    _, y_down = _apply(h, 640.0, 580.0)
    assert (x0, y0) == pytest.approx((0.0, 0.0), abs=1e-9)
    assert x_right > x0
    assert y_down < y0


def test_committed_calibration_matches_generator():
    committed = yaml.safe_load(
        (_SIM / "config" / "gz_head_on_probe_calibration.yaml").read_text()
    )
    generated = gz_cal.build_calibration_dict()
    assert np.allclose(committed["homography"], generated["homography"], atol=1e-12)
    assert np.allclose(committed["intrinsics"], generated["intrinsics"], atol=1e-9)
    assert committed["image_size"] == generated["image_size"]


def test_generator_camera_matches_world_sdf():
    sdf = (_SIM / "worlds" / "head_on_probe.sdf").read_text()
    block = sdf[sdf.index('<model name="overhead_camera">'):]
    pose = [float(t) for t in re.search(r"<pose>([^<]+)</pose>", block).group(1).split()]
    hfov = float(re.search(r"<horizontal_fov>([^<]+)</horizontal_fov>", block).group(1))
    width = int(re.search(r"<width>(\d+)</width>", block).group(1))
    height = int(re.search(r"<height>(\d+)</height>", block).group(1))
    assert pose == pytest.approx(list(gz_cal.CAMERA_POSE_XYZ_RPY), abs=1e-9)
    assert hfov == pytest.approx(gz_cal.HORIZONTAL_FOV_RAD, abs=1e-6)
    assert (width, height) == (gz_cal.IMAGE_WIDTH, gz_cal.IMAGE_HEIGHT)
