# Gazebo Harmonic feasibility probe image (exploratory, not a supported stack).
# Base follows the M6 2026-09-16 Jazzy container recipe in
# docs/implementation_notes.md: plain ros:jazzy, apt opencv 4.6.0 (legacy
# aruco API; no pip opencv-contrib on top, see detection.py segfault note).
FROM ros:jazzy

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        ros-jazzy-ros-gz \
        ros-jazzy-navigation2 \
        ros-jazzy-nav2-bringup \
        ros-jazzy-turtlebot3-gazebo \
        ros-jazzy-turtlebot3-description \
        python3-colcon-common-extensions \
        python3-opencv \
        python3-jsonschema \
        python3-pip \
        xvfb \
        mesa-utils \
        libegl1 \
        libegl-mesa0 \
        libgl1-mesa-dri \
    && rm -rf /var/lib/apt/lists/*

# requests/Pillow: M5 imports reasoning.vlm, whose backends import requests at
# module load even under the mock backend (stage D). First installed live into
# the probe container on 2026-11-19; baked into the image so runs need no pip.
RUN pip3 install --no-cache-dir --break-system-packages "pydantic>=2.7" "requests>=2.32" "Pillow>=10.0"

# Fail the build if apt OpenCV lacks the aruco API M1's detection.py uses.
RUN python3 -c "import cv2; assert hasattr(cv2, 'aruco'); assert hasattr(cv2.aruco, 'DetectorParameters_create'); print('cv2', cv2.__version__, 'aruco ok')"

ENV FASTRTPS_DEFAULT_PROFILES_FILE=/ws/config/dds/fastdds.xml

WORKDIR /ws
