# Gazebo Harmonic Feasibility Probe: Plan

**Prepared:** 2026-11-19
**Branch:** `exp/gazebo-harmonic-probe` (local, from `demo/campaign-kits` @ 52b4275)
**Status:** awaiting owner go-ahead. Nothing is installed or built yet.

Exploratory only. No number from this probe is pooled or compared with the
Isaac Sim thesis results.

## Host

- This Mac: arm64 (Apple Silicon), 16 GB RAM, 8 cores. Docker Desktop is
  installed but the daemon is not running.
- Docker on macOS has no GPU passthrough. The overhead camera (and the lidar,
  if it is a gpu_lidar) will most likely render on llvmpipe (Mesa software
  rendering). I will confirm this from the Ogre2 log, not assume it.
- No cloud resources. If stage A or B fails because of the host, I stop and
  report which host is needed and why.

## What exists today (already checked, read-only)

The Gazebo starting points are empty placeholders:

- `worlds/warehouse.world` is SDF 1.6 with only ground_plane and sun.
- `models/aruco_turtlebot3/` and `models/warehouse_assets/` hold only `.gitkeep`.
- `launch/warehouse_world.launch.py` returns an empty `LaunchDescription`.
- `swarm_simulation/scenarios/head_on_deadlock.yaml` is a 3-line stub.

The real scenario is `isaac/config/scenarios/head_on_deadlock.yaml`:

- Spawns at x = ±1.5. Goals at x = ∓2.5.
- Corridor 0.55 m × 2.0 m, centred at x = 0.
- Physics at 60 Hz, rendering at 30 Hz.

M1 expects:

- Dictionary DICT_4X4_50, markers 0.12 m.
- Camera 1280×960 at 30 fps.
- A 6 m region of interest.

## Container

Base image is plain `ros:jazzy` (arm64), which follows the M6 2026-09-16
recipe. On top of it I install:

- `ros-jazzy-ros-gz`, which brings Gazebo Harmonic.
- `ros-jazzy-navigation2` and `ros-jazzy-nav2-bringup`.
- The TurtleBot3 Gazebo packages.
- `python3-opencv`, plus `pydantic>=2.7`.

Before building, I check that each package has an arm64 build in the package
index. My estimate is a 3–5 GB image, and I will give Docker 8 GB of memory and
6 CPUs. Runs are headless (`gz sim -s`), with a FastDDS UDP profile, and
cmd_vel is bridged as TwistStamped.

## Stages

Each stage has a gate. If a gate fails, I stop and report the exact error.

| Stage | What runs | Measured |
| --- | --- | --- |
| A | gz-sim headless with one Burger and a camera sensor | Sim starts; renderer from Ogre log (GPU vs llvmpipe) |
| B | Overhead camera bridged to `/camera/image_raw`. ArUco marker visual on each robot. Calibration file generated from the camera pose (Gazebo equivalent of `isaac/vgu_sim/calibration.py`). Stock M1 `perception_node`. | Camera Hz at `/camera/image_raw`. Detection rate = frames where both markers are detected ÷ frames received, over ≥ 300 frames. |
| C | Head-on corridor world: two namespaced Burgers, lidar, odom, `/clock`, Nav2 per robot (existing M4 params) | Both Nav2 stacks reach `active`, robots drive toward their goals. RTF with camera on, and with rendering sensors off. |
| D | Full stack (M1, M5, M3, M4) with the existing mock-decision backend (`config/mock_decisions/head_on_yield.json`) | Stall trigger fires, M3 grounds the decision, M4 dispatches a command (log lines). Whether the manoeuvre completes is reported, not required. |

Stage D keeps the M3 grounding validation and the M4 safety checks in the loop.
No hand-published commands, and no ROS 2 topic is renamed (bridges map onto the
existing names).

## Deliverables

- `docs/reports/2026-11-19_gazebo_harmonic_feasibility.md`. It leads with the
  yes/no answer and the numbers, marks inferred items as such, and includes a
  porting estimate for each `isaac/vgu_sim` file (Q5).
- A dated entry in `docs/implementation_notes.md` (M6).
- Probe files (world SDF, launch, bridge config, Dockerfile) on the branch.
  Commits are local only, with no push or merge.
- Code and runs go through sonnet/opus subagents.

## Time-box

About one working session. If llvmpipe camera rendering makes RTF unusable
(< 0.3), I report that and stop, noting MVSim as the fallback without building
it.
