# Gazebo Harmonic Feasibility Probe (M6)

**Prepared:** 2026-11-19

**Revision history:**

- Initial draft: stages A–D measured in one session (one closed-loop run), porting estimate.
- Rev 2 (2026-11-19, 02:05 +07): M1 anomaly root-caused. robot_1's final arrival in stage D is downgraded to unverified (wheel-odometry drift). Command ids added.
- Rev 3 (2026-11-19, 03:45 +07): ground-truth logger, stage D re-run scored against ground truth, true-pose odometry tried and backed out.
- Rev 4 (2026-11-26): adoption gates measured: spawn-relative true-pose odometry (gate 1 pass), five scored head-on runs (gate 2 pass, 3 of 5), four-robot RTF (gate 3 fail against the provisional 0.28), reroute-failure root cause.
- Rev 4.1 (2026-11-26): final-review fixes: exploratory labels, concrete run ids, RTF methods named, GPU reference sourced, watchdog path corrected; the run script keeps the intersection scenario RTF-only.
- Rev 5 (2026-11-27): owner item 4 root-caused and fixed. robot_1's post-yield barrier crawl came from the Gazebo lidar's 1 cm range noise tripping the shared `forward_stop` polygon. The noise was zeroed and 3 of 3 post-hoc runs passed. The Gazebo watchdog now reuses Isaac's `spin_in_thread`.

**Branch:** `exp/gazebo-harmonic-probe` (local, not pushed), forked from `demo/campaign-kits` @ `52b4275`.
**Plan:** `docs/superpowers/plans/2026-11-19-gazebo-harmonic-probe.md`.

> Exploratory work. Every number here was measured with Gazebo Harmonic in Docker on an
> Apple-silicon Mac using software rendering. None of it may be pooled or compared with
> the thesis results, which were all measured on Isaac Sim.

---

## Answer

**Yes, feasible, with one caveat: rendering speed on this host.** All four gates passed on
this Mac without a GPU.

- The stack ran in Gazebo Harmonic with no changes to the ROS 2 topic contract.
- The closed loop went from a stall trigger through M3 grounding and M4 dispatch to a
  resolved head-on deadlock. It used the scripted (mock) VLM answer.
- This was a single run, so it shows the loop is possible. It says nothing about how
  reliably it works.

**Re-run with ground truth (Rev 3).**

- One stage D re-run was scored against Gazebo's true poses.
- **robot_2 arrived:** 0.227 m from its goal.
- **robot_1 did not arrive:** it stopped 2.94 m from its goal, after five reroutes failed and a
  sixth was still pending when the run was stopped.
- **The probe's answer to Q4:** the loop reliably fires, grounds and dispatches, and it resolves
  the first robot's passage. Full two-robot resolution was **not** achieved in a run that was
  checked against ground truth.

**Adoption gates (Rev 4).** Gates 1 and 2 pass and gate 3 fails against the provisional 0.28
RTF threshold. See "Adoption Gates (Rev 4)" for the verdict and the numbers.

**Correction (Rev 2).** robot_1's final "goal reached" in stage D is **not verified**. It rests
only on Nav2 success over DiffDrive wheel odometry. Wheel odometry drifts badly when the robot
is in contact with a wall, and in Gazebo the odometry is not ground truth. See the M1 Anomaly
section below. robot_2's arrival is confirmed by M1. A probe-file fix is needed before any
further closed-loop runs: publish odometry from the true pose.

| Question | Answer | Evidence |
|---|---|---|
| 1. Two-robot head-on scene headless with our stack | **Yes.** Two namespaced Burgers, each with lidar, odom, `cmd_vel_safe` and its own Nav2, on sim clock. Both Nav2 stacks went active, and the robots met and stalled mid-corridor. | Stage C |
| 2. Overhead camera → `/camera/image_raw` → M1 detects markers | **Yes.** 100 % both-marker detection (1026/1026 frames), position error ≤ 1.0 cm, heading error 0. Renderer is **llvmpipe** (software), not a GPU. | Stage B |
| 3. Real-time factor | Static scene: **0.285** with the full-rate camera, **0.83** with the camera at 5 Hz, **0.99** with no camera subscriber. Full loop (camera at 5 Hz, two lidars, two Nav2 stacks): **0.51–0.61**. | Stages B, C |
| 4. Closed loop to stall trigger and dispatched command | **Yes, with the scripted mock decision** (`config/mock_decisions/head_on_yield.json`). The run went stall trigger → M3 grounding `ok` → M4 dispatch → yield and escort → robot_2 at its goal (confirmed by M1). A second trigger then led M3 to reject a yield and ground a `reroute`. robot_1's later 'goal succeeded' is **unverified** (odometry drift, see the M1 Anomaly section). | Stage D |
| 5. Porting work | About 57 % of `isaac/vgu_sim` (about 2,900 of 5,100 lines) is reusable as is. About 2,200 lines need a rewrite, mostly the runner, scenario builder and ROS graph wiring. The repo's existing Gazebo assets were empty stubs. | Porting estimate (inferred) |

---

## Host and Container

- **Host:** macOS arm64 (Apple silicon), 16 GB RAM, 8 cores.
- **Docker Desktop:** 8 GB, 8 CPUs; the container is capped at `--cpus=6`.
- **GPU:** none in the container. `/dev/dri` is absent.
- **Image:** `vgu-gz-probe:jazzy`, 3.94 GB, built from `ros:jazzy` by
  `docker/gazebo_probe/Dockerfile`.
- **Package versions** (arm64 candidates, from `apt-cache policy` in the container):

  | Package | Version |
  |---|---|
  | `ros-jazzy-ros-gz` | 1.0.25 |
  | Gazebo Sim (Harmonic) | 8.15.0 |
  | `navigation2` / `nav2-bringup` | 1.3.14 |
  | `turtlebot3-gazebo` / `turtlebot3-description` | 2.3.7 |
  | `python3-opencv` (provides `cv2.aruco`) | 4.6.0 |

- **Cloud resources:** none.

---

## Stage A: Headless Gazebo and Renderer

**PASS.** `gz sim -s -r` started on the first attempt. Ogre found no X display and fell back
to headless EGL. Quoted from `~/.gz/rendering/ogre2.log`:

```text
EGL Device: EGL_MESA_device_software EGL_EXT_device_drm_render_node #0
GL_VERSION = 4.5 (Core Profile) Mesa 25.2.8-0ubuntu0.24.04.5
GL_RENDERER = llvmpipe (LLVM 20.1.2, 128 bits)
```

The renderer is therefore **llvmpipe software rendering**, not a GPU.

---

## Stage B: Overhead Camera and M1 Detection

**PASS.**

**World** (`ros2_ws/src/swarm_simulation/worlds/head_on_probe.sdf`):

- A 0.55 m × 2.0 m corridor at x = 0, built from two 2.0 × 0.325 × 0.9 m blocks.
- Two TurtleBot3 Burgers spawned at (−1.5, 0, yaw 0) and (+1.5, 0, yaw π).
- Each robot carries an `aruco_marker_link` at z = 0.21 m with marker id 1 or 2 from
  DICT_4X4_50. The markers are 0.12 m and use the Isaac marker textures.

**Camera:**

- 1280×960, mounted at (0, 0, 3) looking straight down.
- Uses the same horizontal field of view as Isaac (fx = fy = 640.15).
- Calibration comes from `scripts/gz_overhead_calibration.py`. Its homography matches the
  Isaac one to about 3e-5 m.

**Pipeline:** the camera is bridged by `ros_gz_image` to `/camera/image_raw` and read by
the stock M1 `perception_node`. Both robots were static during these measurements.

| | Camera 30 Hz (primary) | Camera 5 Hz (variant) |
|---|---|---|
| `/camera/image_raw` rate, wall clock | 8.67 Hz | 4.12 Hz |
| RTF (camera bridged, M1 running) | 0.285 | 0.831 |
| Frames with both markers detected / frames received | 1026 / 1026 (100 %) | 503 / 503 (100 %) |
| Position error, robot_1 / robot_2 | 0.0104 m / 0.0062 m | same |
| Heading error | 0.000 rad | 0.000 rad |

**Reading the table:**

- **Camera rate.** `update_rate` is counted in simulation time, so the wall-clock camera
  rate is about `update_rate × RTF`.
- **`ros2 topic hz` under-reports.** It showed 1.5–2.1 Hz because Python deserializes the
  3.7 MB images. The table uses a raw subscriber instead, and M1's own frame count agrees.

**RTF by configuration** (60 s windows from the `/stats` deltas, 1 ms physics step):

| Configuration | RTF |
|---|---|
| Camera bridged, M1 running | 0.285 |
| Camera in the world, no subscriber | 0.990 |
| Camera removed | 0.984 |
| Camera removed, `/scan` subscribed | 0.957 |

**Interpretation:**

- The whole slowdown comes from llvmpipe rendering the full-rate camera. Gazebo renders a
  camera only while something subscribes to it.
- The thesis Isaac runs had RTF 0.18–0.40, but the two numbers must not be compared as
  results.
- The 5 Hz camera is still above the 0.5–2 Hz rate at which Layer 2 reasons.

**Fixes found:**

1. The marker heading came out offset by +π/2 for a yaw-0 robot, the same offset Isaac
   has. Adding a −90° yaw on the marker link, as `marker_asset.py` does, fixed it.
2. `colcon --symlink-install` copies `worlds/` rather than linking it, so world edits need
   a rebuild of `swarm_simulation`.

**Not tested in this stage:** markers on moving robots, and occlusion during the meeting.

---

## Stage C: Two Robots with Nav2

**PASS.** This stage and stage D come from one run, with the camera at 5 Hz to keep it short.

**Robot models.**

- The stock TurtleBot3 model publishes unscoped topics (`/cmd_vel`, `/odom`, `/scan`, `/tf`).
- `scripts/gz_make_robot_models.py` therefore generates `models/gz_burger_robot_{1,2}`.
  Each model publishes `/robot_N/{scan,odom,cmd_vel_safe,imu,joint_states}` with frame ids
  `robot_N/...` and a 10 Hz lidar.

**TF and command bridging.**

- DiffDrive TF is bridged for each robot and remapped onto the one global `/tf`.
- The two static edges (`base_footprint`→`base_link`→`base_scan`) come from
  `static_transform_publisher`.
- `cmd_vel_safe` is bridged as plain `Twist`, because `nav2_params.yaml` has
  `use_stamped_cmd_vel: false`.
- The Isaac `cmd_vel` watchdog runs unchanged.

**Nav2.**

- `localization:=static`. Note that the Isaac `fc_launch.sh` uses `camera`.
- Map: `maps/warehouse_map_head_on_deadlock.yaml`.
- FastDDS UDP profile `config/dds/fastdds.xml`, all inside one container.

**Measured:**

- `Managed nodes are active` was logged for robot_1, robot_2 and the shared map server.
- Goals came from M5's own initial tasks (±2.5 m) through M4's client. No goal was sent by hand.
- Topic and frame checks:
  - `/robot_N/scan` carries frame `robot_N/base_scan`.
  - The child frame of `/robot_N/odom` is `robot_N/base_footprint`.
  - TF `robot_2/odom`→`robot_2/base_scan` resolves.
- **The robots met mid-corridor.**
  - M1 placed them at (−0.14, 0.00) and (0.23, 0.07), 0.37 m apart, which is below the
    0.45 m floor.
  - The safety monitor latched `min_distance_violation` for both robots.
  - robot_1's Nav2 goal was cancelled by a client about 12 s before the trigger, and M5's
    trigger named robot_2 only. So this was a stall at the safety layer, not a pure Nav2
    deadlock.
- **RTF in this run:**

  | Window | RTF |
  |---|---|
  | Idle, both Nav2 stacks up | 0.611 |
  | Around the trigger (stall and yield) | 0.522 |
  | robot_1 driving | 0.514 |

  Compared with stage B, the two lidars plus Nav2 cost about 0.3 RTF. No RTF was taken for
  the approach alone.
- **Sensor rates in wall time:**
  - Scan: 5.0 Hz, about 9.8 Hz in sim time, so on target.
  - Camera: about 2.0 Hz, about 3.9 Hz in sim time, below the 5 Hz `update_rate`.

**Not measured:**

- RTF with rendering sensors off during motion.
- Repeat runs.

---

## Stage D: Closed Loop to Dispatched Command

**PASS (with the scripted mock decision).**

**Stack:**

- M1: stock `perception_node` with the Gazebo calibration.
- M5: backend `mock` with `VGU_MOCK_DECISION_FILE=config/mock_decisions/head_on_yield.json`.
  It ran from a gitignored copy of the orchestrator config, and `.env` was not sourced.
- M3: derived grounding.
- M4: `execution.launch.py`.
- The `cmd_vel` watchdog.

Nothing was hand-published. The grounding and safety checks stayed active throughout.

**Key log lines:**

```text
[orchestrator_node]: starting analysis request=3d6500d0e32646fa83a26e22542aab70 robots=['robot_2'] reason=1 robot(s) stalled >= 12.0s order=id_asc
[orchestrator_node]: dispatch request=3d6500d0e32646fa83a26e22542aab70 command=3d6500d0e32646fa83a26e22542aab70-yield robot=robot_1
[command_bus_node]: escort robot_2: COMPLETED escort complete: moved 2.672 m
[orchestrator_node]: starting analysis request=fc527ae592e941a09b281e10e54749d9 robots=['robot_1'] reason=1 robot(s) stalled >= 12.0s order=id_asc
```

**Sequence:**

1. **Decision.** The artifact `3d6500d0…json` records `backend_id: mock`,
   `parse_status: valid`, `attempts: 1` and `strategy: yield`.
2. **Grounding.** M3 returned `terminal_stage=ok`. It grounded a yield with a 1.65 m backup
   for robot_1 and an escort of robot_2.
   - Two degradations were recorded: `roles=legacy-convention` and
     `retreat=default:no_choice`. Stage 2 was skipped because no backend was available.
3. **Safety chain.** The watchdog logged `relay hold engaged` for both robots. It released
   the hold once M4 exempted the pair `robot_1+robot_2`.
4. **Execution.** robot_1 backed up to (−1.79, −0.25). robot_2 was escorted 2.67 m and
   arrived at its goal (−2.5, 0), 0.11 m off.
5. **Second stall.** robot_1 then stalled at the corridor mouth.
   - collision_monitor kept toggling `forward_stop`.
   - The planner logged `failed to plan from (-0.82, 0.05)`.
   - That produced a second trigger.
6. **Second grounding.** M3 rejected the yield
   (`park point needs a 2.599 m backup, outside band [0.5, 2.0] m`). It grounded a
   `reroute` for robot_1 and `temporary_wait` for robot_2.
7. **Resolution: unverified.** Nav2 reported `bt_navigator: Goal succeeded` for robot_1,
   with odometry TF at (2.42, −0.04). That TF is wheel odometry, not ground truth, and the
   arrival is **not verified** (see the M1 Anomaly section).

**Command traceability.** M3 rejecting a yield that needs a 2.6 m backup, which is outside
the [0.5, 2.0] m band, and grounding a reroute instead is the expected grounder behaviour.

| Trigger | Request | Command id | robot_1 | robot_2 |
|---|---|---|---|---|
| 1 | `3d6500d0e32646fa83a26e22542aab70` | `3d6500d0e32646fa83a26e22542aab70-yield` | `yield` | `temporary_wait` |
| 2 | `fc527ae592e941a09b281e10e54749d9` | `fc527ae592e941a09b281e10e54749d9-reroute` | `reroute` | `temporary_wait` |

The decision artifacts are in `ros2_ws/log/probe/<request>.json`, which is gitignored.

**Anomaly found** (root cause in the M1 Anomaly section below).

- At the end, M1 reported robot_1 STALE at (−2.36, −2.01), while TF put it at (2.42, −0.04).
- M5 accepted the arrival as `check=stale_estimate`.
- This is a wrong marker estimate on a moving robot under Gazebo, and it needs a look before
  any further runs.

**Environment fixes during the run:**

- M5 imports `requests` at import time even under the mock backend
  (`reasoning/vlm/anthropic_backend.py`). `requests` and `Pillow` were pip-installed into the
  running container and added to the Dockerfile. The image has not been rebuilt since that
  change.
- `jsonschema` stays at the apt version 4.10.3, because pip cannot uninstall it. The repo
  asks for ≥ 4.22; imports work.
- colcon needed `--merge-install`.

---

## Porting Estimate (Q5)

**Status: inferred.** The line counts are exact (`wc -l`). Everything else comes from
reading file headers, imports and grep hits, not every line.

**What already exists for Gazebo in the repo: effectively nothing.** Before this probe:

- `worlds/warehouse.world` held only a ground plane and a sun.
- `models/aruco_turtlebot3/` and `models/warehouse_assets/` contained only `.gitkeep`.
- `warehouse_world.launch.py` returned an empty `LaunchDescription`.

**What carries over on the ROS 2 side (inferred):**

- `config/nav2_params.yaml`
- `nav2_robot.launch.py` and `nav2_navigation.launch.py`
- the roughly 28 map pairs in `maps/`
- every non-M6 package

| File | Lines | Reusable as is | Gazebo equivalent | Size |
|---|---|---|---|---|
| `config.py` | 1311 | ~95 % | keep | S |
| `runner.py` | 602 | ~30 % | `ros_gz_sim` launch, `/world/*/control`, ground truth from `/world/*/pose/info` | L |
| `scenario_builder.py` | 510 | ~25 % | SDF world generator | L |
| `ros_graphs.py` | 375 | ~5 % | `ros_gz_bridge` YAML plus DiffDrive / OdometryPublisher / gpu_lidar / camera systems | L |
| `validation.py` | 278 | ~35 % | validate the SDF; reuse the frustum and clearance math | M |
| `acceptance_logging.py` | 259 | ~70 % | feed it poses from `/world/*/pose/info` | M |
| `oracle.py`, `family_oracle.py` | 385 | ~95 % | keep | S |
| `warehouse_builder.py` | 159 | ~15 % | SDF world generator | M |
| `cmd_vel_watchdog_node.py`, `cmd_vel_watchdog.py` | 269 | ~95 % | keep (plain rclpy) | S |
| `robot_asset.py`, `robot_drive.py` | 249 | ~10 % | TurtleBot3 SDF plus the DiffDrive plugin | M |
| `marker_asset.py` | 90 | ~15 % | SDF visual with a texture; done in this probe | M → done |
| `calibration.py` | 126 | ~95 % | keep; done in this probe | S → done |
| `lidar.py` | 61 | 0 % | `gpu_lidar` in SDF | S |
| `event_scheduler.py` | 138 | ~85 % | `gz service /world/*/create` and `/remove` | S |
| others (`load_prop_asset`, `obstacle_asset`, `paths`, `diff_drive_oracle`) | 290 | ~40 % | SDF visual or box models | S |

**Totals:** about 2,900 lines (~57 %) reusable and about 2,200 lines to rewrite.

**Highest risks:**

1. **The per-robot TF and topic contract.**
   - Frames prefixed with the robot id (`<id>/odom`, `<id>/base_footprint`, `<id>/base_scan`)
     on a single shared `/tf`.
   - Topics `/<id>/scan` and `/<id>/odom`.
   - The stock TurtleBot3 model publishes unscoped topics.
2. **The safety chain.** The `/<id>/cmd_vel` → watchdog → `/<id>/cmd_vel_safe` path must be
   kept, and Nav2 on Jazzy publishes TwistStamped.
3. **Ground truth.** It is not a ROS topic, so it needs a `/world/*/pose/info` sampler.
4. **Marker and lidar heights.** The marker must stay at 0.21 m, above the lidar plane at
   0.172 m.

---

## M1 Anomaly: Root Cause (2026-11-19)

**Symptom.** At the end of stage D, M1 reported robot_1 STALE at (−2.36, −2.01). The odometry
TF had it at (2.42, −0.04), next to its goal. M5 accepted the arrival as
`check=stale_estimate`.

**Verdict.** M1 behaved as designed. The "truth" was wrong.

- M1 kept robot_1's last-seen pose. That pose is where the marker leaves the bottom edge of
  the image.
- The comparison value was wheel odometry, not ground truth. `/robot_N/odom` and its TF come
  from the DiffDrive plugin's wheel integration, and that integration drifts badly when a
  robot is in contact with a wall.
- The cause is in the probe's robot models, **not in M1**. `swarm_perception` was not changed.

**Hypothesis (b), wrong homography or false detection: refuted.**

- M1 was within 1 cm at ten static off-axis poses, which is the resolution of the pose script:
  - (1.5, 1.0), (−1.0, −1.5), (2.5, 0) and (2.42, −0.04);
  - the four corners (±2.6, ±1.9);
  - (−2.36, −2.01), and (0, 1.5) at yaw 90°.
- The signs of x and y are both correct.
- robot_1 is detected at its goal pose (`frame_goal_242_m004.png`).
- No spurious robot_1 detection occurred in the whole session.

**Hypotheses (a) and (d), STALE as the last-seen pose at the image edge: confirmed as a
mechanism.**

- At x = −2.36, M1 still detects the marker at y = −2.03.
- From y = −2.05 it reports STALE and holds (−2.36, −2.03).
- The reported point (−2.36, −2.01) is pixel ≈ (98, 941). The marker's lower edge is then at
  v ≈ 955 of 960.
- A robot leaving the top edge froze at (−0.33, +2.01) in the same way.
- Frames: `frame_edge_m236_m201.png` (detected) and `frame_edge_m236_m210.png` (STALE).
- The usable image extent at marker height is about ±2.79 × ±2.09 m. That is smaller than the
  6 m ROI in y.

**Wheel odometry is not truth in Gazebo: measured.**

| Test | Odometry | Truth |
|---|---|---|
| Teleport (`set_pose`) | unchanged | moved |
| Pushed nose-on into a barrier for about 20 s | +3.06 m | 0.36 m |
| Forward plus turn while pressed on a barrier end (run 1) | +3.07 rad | −0.20 rad |
| Forward plus turn while pressed on a barrier end (run 2) | +2.80 rad | ≈ 0 rad |
| Free spin | 1.41 rad | 1.30 rad |

**Inferred, not measured.** The run did not log `/perception/scene_state` or ground truth.

- During the reroute, Nav2 logged `Collision Ahead - Exiting Spin`, `backup failed` and
  `Failed to make progress`.
- Suppose the odometry yaw was about 125° off. Then robot_1's odometry path east to
  (2.42, −0.04) corresponds to a real path toward the lower left. That path crosses the last
  detectable line, y ≈ −2.03, at x ≈ −2.37, which matches the STALE pose.

**Hypothesis (c), occlusion: real, but elsewhere.**

- The 0.9 m barriers hide robots that sit beside them. A robot at (0, 0.64) is invisible
  (`frame_wall_occl_0_064.png`).
- The hidden band is about 0.6 < |y| < 0.86. The corridor interior is not affected.

**Fixed in this pass:**

- `05728bb`: the world SDF camera `horizontal_fov` was 1.5703182, and the generator uses
  1.5705577. The error was below 1 mm, and the fix has not been re-measured in simulation.
- `43a93c7`: `tests/unit/test_gz_overhead_calibration.py`. It checks the homography against an
  independent pinhole projection at 9 off-axis points, the axis directions, that the YAML
  matches the generator, and that the SDF matches the generator. Result: 12 passed. The test
  caught the FOV mismatch.

**Not fixed: odometry.** Recommended fix:

- Publish odometry and TF from the true pose with `gz-sim-odometry-publisher-system`, and turn
  off DiffDrive's odometry and TF.
- Check whether that plugin reports world pose or pose relative to the start. The static
  `map→robot_N/odom` transform sits at the spawn pose, so one of the two must be adjusted to
  agree with the other.
- Then re-run the closed loop with ground truth logged (`gz model -m robot_1 -p`).

**Note for M5 (outside the probe).** M5 accepted a `stale_estimate` arrival while the stale
pose was about 5 m from the goal. Whether M5 should reject that case is an owner decision.

**Evidence.** The helper scripts and frames are in `ros2_ws/log/probe/`, which is gitignored.

---

## Ground Truth and Stage D Re-run (2026-11-19)

**Ground-truth logger.** Commit `f7c1a32`:
`scripts/gz_ground_truth_logger.py` and `tests/unit/test_gz_ground_truth_logger.py` (7 tests
passed).

- **Source.** It reads `gz topic -e -t /world/head_on_probe/dynamic_pose/info --json-output`.
  The ROS bridge was not usable: its Pose_V→TFMessage conversion leaves `child_frame_id` empty,
  so robots cannot be told apart.
- **Output.** JSONL at 5 Hz wall time.
- **`score` subcommand.** It computes the final distance to goal, and arrived = distance
  ≤ 0.25 m.
  - The 0.25 m tolerance is a probe choice.
  - The config tolerances are `goal_reached_tolerance_m` 0.15, `arrival_position_tolerance_m`
    0.35 and `arrived_radius_m` 0.5.
  - The verdicts below are the same at 0.25 and at 0.35. At 0.15, robot_2 would fail.
- **Scope.** This record is used only for scoring. M1 and odometry are not involved.

**Re-run.** The configuration was the same as the first run: camera at 5 Hz, DiffDrive wheel
odometry, mock `head_on_yield.json`. Logs are in `ros2_ws/log/probe/rerun_*`, which is
gitignored.

| | First run | Re-run (scored against ground truth) |
|---|---|---|
| Trigger 1 | robot_2 stalled; yield with escort | both stalled (`17cf5fedb29f4c9a9b4418cc118de5b0`); yield with escort |
| robot_2 | arrived, per M1 (0.11 m) | **arrived: 0.227 m (ground truth)**; M5 logged `distance_m=0.23 check=within_tolerance` |
| Later triggers | 1 reroute, "completed" | 5 reroutes `failed`, 1 pending at the stop |
| robot_1 | Nav2 "goal succeeded" on odometry; M1 STALE; unverified | **not arrived: final ground truth (−0.44, 0.00), 2.94 m from goal**; no M5 arrival line |
| RTF | 0.51–0.61 | 0.455–0.564 |

**Details:**

- **Reroute requests:**
  - `e0820dcde90f4e5da0369260346fc2db`
  - `92c4b9c1c6b94647861650691f639d64`
  - `e146f187f09849a1840d4e388a76f9c1`
  - `9e5e689211b44161be164518a941728b`
  - `a5dfed27edf9403eba7332957e6942ba`
- **Why the reroutes failed:**
  - Stage 2 was skipped with `no_candidates`.
  - The Nav2 planner logged `failed to plan from (-0.29, 0.09) to (2.50, 0.00)` in a loop.
- **M1 at the end** agreed with ground truth to within about 0.02 m.
- **Odometry error for robot_1 at the stop:** x read −0.21, true x −0.44.
- **Caution:** two runs with different outcomes say nothing about rates.

**True-pose odometry for Nav2: tried, then backed out.** It was not committed. The patch is at
`ros2_ws/log/probe/rerun_gtodom_odompub.patch`.

- **What it was.** An OdometryPublisher on each robot, with DiffDrive odometry moved to
  `wheel_odom`.
- **It matched ground truth:**
  - After a wall push, odometry read y = 0.7139 against a true 0.7136.
  - After a teleport, odometry followed exactly.
- **Why it was backed out.**
  - It publishes the world pose.
  - M4 assumes each robot's odometry frame starts at its spawn pose, with yaw 0 as the spawn
    heading (`crossing_chain.py`, `nav2_adapter.py`).
  - With robot_2 spawned facing π, its escort drove the wrong way. In an extra probe run it
    ended at (0.99, −0.04), 3.49 m from goal. That run is not stage D evidence.
- **What a working version needs.** Odometry expressed relative to the spawn pose, for example
  through OdometryPublisher's offsets. That was not checked.
- **Caveat even if it works.** True-pose odometry is a simulation convenience. Real robots have
  drifting odometry, so it would hide failures that drift causes, such as Nav2 reporting success
  at the wrong place. The ground-truth logger is the part to keep for scoring, either way.

---

## Adoption Gates (Rev 4)

All numbers in this section are exploratory: Gazebo Harmonic in Docker on an Apple-silicon Mac,
software rendering, none comparable with the Isaac thesis results. Plan:
`docs/superpowers/plans/2026-11-25-gazebo-adoption-gates.md` (`829dc1c`). Run script: `06d4567`.

### Verdict

- On this Mac, Gazebo is adequate for two-robot development and regression work: gates 1 and 2 pass.
- It does not meet the proposed bar for four-robot experiments: gate 3 fails against the provisional 0.28 threshold.
- The owner decides whether to accept the slower real-time factor (RTF), try a bigger CPU host, or keep Isaac for four-robot work.

| Gate (exploratory) | Result | Basis (exploratory) |
|---|---|---|
| 1. Spawn-relative true-pose odometry | **PASS** | Sub-millimetre against ground truth, robot_2 included (spawn yaw π). M4 unchanged. |
| 2. Two-robot head-on, ground-truth scored | **PASS** under the pre-registered rule (at least 1 of 5) | 3 of 5 runs had both robots arrive. |
| 3. Four-robot RTF | **FAIL** against the provisional 0.28 threshold | Driving RTF about 0.176; the owner has not confirmed the threshold. |

### Gate 1: Spawn-Relative True-Pose Odometry

Commits `2789e25` (odometry relay) and `fbafa47` (spawn-mismatch guard).

**OdometryPublisher facts (gz-sim 8.15.0, source at tag `gz-sim8_8.15.0`, `OdometryPublisher.{cc,hh}`):**

- It publishes the world pose: `worldPose(this->model.Entity(), _ecm)` (cc:389). Twist is body-frame.
- Its offsets are body-fixed and right-multiplied: `rawPose * this->offset` (cc:392). They cannot
  express a spawn-relative frame, which needs `inverse(X_spawn) * X_world`. `rpy_offset = -spawn_yaw`
  would fix yaw only.
- It always publishes a TF. Without `tf_topic` it goes to `/model/<name>/pose`, so the generator
  sets an explicit unbridged `/<id>/world_tf`.
- Consequence: a relay node, `gz_spawn_relative_odom.py`, converts the world odometry into the
  spawn frame and is the single writer of `/robot_N/odom` and the odom TF. DiffDrive odometry now
  goes to the unbridged `/robot_N/wheel_odom`.

**Result (run: Task 2 session, exploratory, tolerance 0.02 m / 0.02 rad).** Maximum error of
`/robot_N/odom` (through Nav2's static `map` to `odom`) against ground truth:

| Window | Robot | Max position (m) | Max yaw (rad) |
|---|---|---|---|
| Whole run, moving | robot_1 | 0.0004 | 0.0002 |
| Whole run, moving | robot_2 (spawn yaw π) | 0.0006 | 0.0002 |
| Whole run, at rest | robot_1 / robot_2 | 0.0004 / 0.0001 | 0.0001 / 0.0001 |

- The check was strict enough to catch drift: DiffDrive `/robot_N/wheel_odom` read y = 3.09 m and 3.01 m after the same session, against about 0.24 m and 0.36 m of real motion.
- One writer: `/robot_2/odom` had 1 publisher, and `/tf` had only the two relays.
- M4's frame convention holds: robot_2 (spawn yaw π) was driven with `linear.x = +0.1`. Ground-truth x changed by −1.076 m and `/robot_2/odom` x by +1.076 m.
- Limit: the comparison does not independently check the spawn constants, because the relay and Nav2's static TF share them. `fbafa47` adds a startup check that logs an ERROR if the first world pose differs from the configured spawn. It logged nothing in any gate 2 or gate 3 run.

### Why Reroutes Failed Before Gate 1 (Rev 3 Anomaly Explained)

Diagnosis from the Rev 3 re-run logs plus a controlled reproduction (Task 3, exploratory,
no code change). The Rev 3 robot_1 failure had one root cause.

- **Cause:** a heading error of about 0.20 rad (0.17 to 0.22 rad within log rounding) in
  robot_1's DiffDrive wheel odometry. Nav2 registered live lidar returns in the map frame
  rotated by that angle, so the south barrier face was painted as a lethal diagonal across the
  0.55 m corridor and NavFn found no path to (2.5, 0).
- Each `ClearEntireCostmap` was followed by a fresh scan that painted the wall again, so it was not stale marks.
- **Reproduction** (exploratory; `ComputePathToPose` to (2.5, 0), 3 attempts per case; scripts and dumps in `ros2_ws/log/task3/`):

| Case (exploratory) | Believed pose | Result |
|---|---|---|
| A4: true-pose odometry (gate 1), fresh Nav2 | truth, (−0.29, −0.12, 0.27) | 3 of 3 planned (112 poses) |
| B0: 0.20 m lateral offset only | (−0.28, 0.08, 0.27) | 3 of 3 planned |
| B: logged pose with +0.20 rad yaw | (−0.28, 0.08, 0.47) | 3 of 3 failed |

- Heading is the only variable that closes the corridor. Only one yaw value (0.20 rad) was injected; no threshold was measured.
- Gate 1's odometry removes the cause. No fix was needed.
- **Not the cause:** inflation (start cell inside the free band), the map-versus-world barrier mismatch, and the M3 `no_candidates` result (a consequence of the fixed mock decision, not a cause).
- **Unexplained:** one transient `Failed to create a plan from potential when a legal potential was found` right after a teleport, cleared by one costmap clear. A teleport artefact is not excluded.

### Gate 2: Two-Robot Head-On, Ground-Truth Scored

Setup (runs 1 to 5, exploratory; logs in `ros2_ws/log/gate2/run_<k>`, k = 1 to 5): HEAD `fbafa47`, `gz_closed_loop.sh <dir> up head_on`, mock decision
`head_on_yield.json`, Nav2 `localization:=static`, no change between runs. Stop rule: both robots
within 0.35 m of goal for 10 s of wall time, or a 900 s wall cap. Scored against Gazebo ground
truth (`score`). Pre-registered pass rule: at least 1 of 5 runs with both robots arrived.

| Run (exploratory) | robot_1 GT distance | robot_2 GT distance | Both arrived | Stop | Triggers |
|---|---|---|---|---|---|
| 1 | 2.143 m | 0.091 m | No | cap, 902 s | 7 |
| 2 | 0.042 m | 0.058 m | Yes | both arrived, 601 s | 4 |
| 3 | 0.049 m | 0.099 m | Yes | both arrived, 542 s | 4 |
| 4 | 1.745 m | 0.097 m | No | cap, 902 s | 7 |
| 5 | 0.045 m | 0.100 m | Yes | both arrived, 422 s | 3 |

- **Result: k = 3 of 5.** The gate passes. These runs only show that the loop can resolve the
  deadlock; five runs give no success rate.
- Per-run RTF windows ranged 0.29 to 0.66. Method: ground-truth sim time over 60 s wall windows (robot_1 ground-truth records), which differs from Gate 3's `/clock`-based `rtf.py`. Minimum available host memory was 5312 MB,
  with no aborts. No spawn-mismatch ERROR appeared in any run.
- In every run the first request was the mock's yield and every later one was a grounded reroute
  (M3 rejected the repeated yield).
- **Failed runs 1 and 4:** the same signature. robot_2 arrived within the first trigger window.
  robot_1 stalled near the south barrier (ground truth y about −0.15) with repeated Nav2
  "Failed to make progress" (15 in run 1, 14 in run 4), and M4's Nav2 leg watchdog fired on
  every reroute command to robot_1 (4 logged in each run). Trigger, grounding and dispatch worked.
  Per the pre-registration this was not investigated. It is owner item 4 below.
- Runs 2, 3 and 5 are consistent with the Task 3 expectation that gate 1's odometry removes the diagonal-wall failure. Runs 1 and 4 do not show which failure remains, because the costmap was not dumped.

### Gate 3: Four-Robot Real-Time Factor

Commits `1d34876` (intersection world and test) and `037dbb6` (test fix). Setup (exploratory):
`intersection` scenario, four robots, four Nav2 stacks, camera at 5 Hz sim time, llvmpipe, Docker
container capped at 6 CPUs (VM 7.65 GiB). RTF is the `/clock` sim advance over wall advance (`rtf.py`), run 3. Logs: the Task 5 session, `ros2_ws/log/t5` (final run), `ros2_ws/log/t5_run1` and `ros2_ws/log/t5_run2` (invalid for driving), `ros2_ws/log/t5_mem`.

| Condition (run 3, exploratory) | RTF per window | Windows |
|---|---|---|
| Idle, four stacks up, camera on | 0.225, 0.216 | 2 windows of 60 s wall |
| Driving, camera on | 0.175, 0.172, 0.182 | 3 windows of about 10 to 11 s wall |
| Camera subscriber off | 0.227, 0.225 | 2 windows of 60 s wall |

- Driving mean about 0.176. Even idle (about 0.22) is below the provisional 0.28, so a longer driving window would not change the verdict.
- The camera is not the bottleneck (0.227 with it off against 0.22 idle). What is the bottleneck was not investigated.
- **Reference:** 0.28 is the Isaac GPU VM figure recorded in `isaac/config/scenarios/intersection_bottleneck.yaml`. This measurement is a Mac container with 6 CPUs and software rendering. A Linux host with more CPUs was not tested.
- **In wall time:** a 300 sim-s scenario at RTF 0.176 takes about 28 wall-minutes.
- M1 detected all four markers in 66 of 66 frames (100 %). Actual container peak was 2.85 GiB. No spawn-mismatch ERROR in any of the 3 runs.
- The Isaac watchdog (`isaac.vgu_sim.cmd_vel_watchdog_node.main`) hardcodes robot_1 and robot_2, so robots 3 and 4 never got `cmd_vel_safe` in the first run. The Gazebo side uses `ros2_ws/src/swarm_simulation/scripts/gz_cmd_vel_watchdog.py` instead.
- M4 and M5 were not run in gate 3. Only the RTF and M1 detection were measured.

### Rev 5: robot_1 Barrier Crawl Root-Caused and Fixed (2026-11-27)

This is a post-hoc batch. It does not change the gate 2 result of 3 of 5, and its three runs give no success rate. All numbers are exploratory.

**Mechanism, from the gate 2 logs.**

- In all five gate 2 runs, robot_1 re-entered the corridor after the yield at ground truth y of about −0.147, heading about 0.
- It then crawled at about 5 mm/s along the south barrier face (y = −0.275). Meanwhile Nav2's collision_monitor toggled `Robot to stop due to forward_stop polygon` 89 to 135 times per run.
- DWB kept commanding up to 0.18 m/s throughout. The `stop` action also zeroes rotation, so the robot could not steer back to the centre.
- Runs 2, 3 and 5 crawled out near the barrier end (x of about 0.8 to 1.0). Runs 1 and 4 hit the 900 s wall cap first. No other event separates the passing and failing runs.
- The M4 `safety stop … min_distance_violation` lines (0.45 m inter-robot rule, about 520 per run) all fall in the first 20 sim-s, during the intended deadlock. They are not the cause.

**One-variable test.** robot_1 was teleported, with robot_2 parked far away and no M4 or M5. Nav2 was sent the goal (2.5, 0) and observed for 30 sim-s. Logs are in `ros2_ws/log/task_fs/` (`report.md`).

| Arm (exploratory) | Lidar range stddev | Start pose | `forward_stop` lines | x progress |
|---|---|---|---|---|
| A1, A2 | 0.01 m (stock) | (0, −0.148, 0) | 11, 16 | 0.12 m, 0.11 m |
| B1, B2, B3 | 0.0 | (0, −0.148, 0) | 0, 0, 0 | 2.46 m, 2.46 m, 2.44 m |
| C1, C2 | 0.01 m | (0, 0, 0) | 0, 0 | 2.41 m, 2.41 m |
| D1, D2 | 0.01 m | (0, −0.10, 0) | 15, 18 | 2.44 m, 2.43 m |

- **Noise is the variable** (A against B), and so is the lateral offset (A against C).
- **D is unexplained.** At y = −0.10 the wall lies 55 mm outside the polygon, yet stops still fired. They did not stall the robot. Where the D stops happen was not measured.
- **Invalid attempts, excluded:**
  - The first B pair actually ran at 0.01, because a BSD `sed -i` edit failed.
  - The first D pair and one B attempt had no map→base_link TF at window start.
  - B4 had Nav2 commanding no forward motion.

**Fix** (`93e98a8`). `gz_make_robot_models.py` zeroes the stock 1 cm lidar range noise, and the four models were regenerated.

- This is a Gazebo modelling choice. Isaac's RTX lidar noise was not checked, so no equivalence is claimed.
- The shared `nav2_params.yaml` and M4 are unchanged.

**Post-hoc closed-loop runs** (`scripts/gz_closed_loop.sh <dir> up head_on`, same stop rule as gate 2; logs in `ros2_ws/log/gate2_fix/run_<k>`):

| Run (exploratory) | HEAD | robot_1 GT distance | robot_2 GT distance | Stop | Triggers | robot_1 `forward_stop` | Corridor transit |
|---|---|---|---|---|---|---|---|
| 1 | `93e98a8` | 0.036 m | 0.099 m | both arrived, 241 s | 2 | 0 | 12.5 sim-s |
| 2 | `93e98a8` | 0.034 m | 0.051 m | both arrived, 240 s | 2 | 0 | 13.0 sim-s |
| 3 | `d8e8bbb` | 0.037 m | 0.101 m | both arrived | 2 | 0 | 12.7 sim-s |

- In gate 2, every run had 89 to 135 stops, and the runs that passed took 422 to 601 s of wall time.
- Run 3 also exercises the watchdog refactor (`d8e8bbb`). After `down`, no watchdog process was left. In the intersection scenario, robots 3 and 4 each had a `cmd_vel_safe` publisher.

**Remaining fragility (owner item 8).** The shared `forward_stop` box (±0.12 m) leaves only 7 mm to the corridor wall when a robot runs 0.15 m off-centre after a yield. Any lidar with centimetre noise will make it crawl there. This concerns the shared config and the M4 manoeuvre, not Gazebo.

---

## Open Questions for the Owner

**1. M5 accepts a stale-estimate arrival that is 5 m from the goal.** It was not changed in
this probe. From `ros2_ws/log/probe/cd_m5.log`:

```text
robot robot_2 arrived at base goal (-2.5, 0.0) distance_m=0.11 check=within_tolerance
robot robot_1 arrived at base goal (2.5, 0.0) distance_m=5.26 check=stale_estimate
```

- `check=stale_estimate` means M5 trusted Nav2's success because M1's estimate was stale.
- In this run, that arrival is unverified (see the M1 Anomaly section).
- Should M5 refuse or flag a stale-estimate arrival when the stale pose is far from the goal?
  That code is shared with the Isaac path.

**2. World design: camera coverage.**

- Markers are detected out to about ±2.79 m in x and ±2.03 m in y, at marker height.
- Robots in the band 0.6 < |y| < 0.86 beside the 0.9 m barriers are occluded.
- The goals (±2.5, 0) are inside the view; robot_1 was detected statically at (2.42, −0.04).
- Any manoeuvre that leaves the band |y| ≤ 2.0, or parks beside a barrier, loses M1 tracking.
  The reroute in stage D appears to have done the first (inferred).
- A ported world should widen the camera's coverage in y, for example with a higher mount or a
  wider field of view. Alternatively, M3/M4 manoeuvres could be kept inside the covered area.

**3. Confirm or replace the 0.28 RTF threshold (Rev 4).** It was provisional. The measured
four-robot driving RTF was about 0.176 (idle about 0.22) (exploratory). Accepting the slower RTF, trying a
Linux host with more CPUs, or keeping Isaac for four-robot work is the owner's decision.

**4. robot_1's Nav2 stall near the south barrier (Rev 4).** In gate 2 runs 1 and 4, robot_1
stalled at y about −0.15 (exploratory) with "Failed to make progress" after trigger, grounding and
dispatch had worked. It was not investigated, per the pre-registration. Investigate it or not?
**Resolved in Rev 5:** Gazebo lidar noise tripping `forward_stop`; fixed in `93e98a8`.

**5. The Gazebo world lacks the map's rack walls (Rev 4).** Stale costmap marks may persist
longer than in Isaac, because rays into open floor clear nothing. This was not checked against Isaac.

**6. The fixed mock decision keeps proposing yield (Rev 4).** After robot_2 has arrived, every
later trigger therefore becomes a reroute.

**7. `ros2_ws/src/swarm_simulation/scripts/gz_cmd_vel_watchdog.py` duplicates the Isaac watchdog's `main` (Rev 4).** It will
drift if that file changes. **Resolved in Rev 5** (`d8e8bbb`): it now calls Isaac's public `spin_in_thread`.

**8. Shared `forward_stop` margin after a yield (Rev 5).** The ±0.12 m polygon leaves 7 mm to the
corridor wall at y of about −0.147, which is where robot_1 re-enters after the yield. Lidar noise of 1 cm was
enough to make it crawl in Gazebo. Should the post-yield re-entry be centred, or the polygon or noise
budget re-checked on Isaac? That would touch the shared config and M4, which are off-limits for this probe.

---

## Next Steps If Gazebo Is Adopted

1. Publish odometry and TF from the true pose: `gz-sim-odometry-publisher-system`, with
   DiffDrive odometry and TF switched off. Then align the static `map→robot_N/odom` transform
   to match. Re-run the closed loop with ground truth logged (see the M1 Anomaly section).
2. Repeat the closed-loop run at least 5 times before quoting any rates.
3. Port `scenario_builder.py` and `runner.py` to SDF generation plus a `/world/*/pose/info`
   ground-truth sampler.
4. Rebuild the image with `requests` and `Pillow` included.
5. Decide the camera rate. 5 Hz keeps the RTF above 0.5 on this host. A Linux host with a GPU
   would remove the llvmpipe cost, but that was not tested.

---

## Fallback

MVSim (lightweight, with Jazzy binaries) is the noted fallback if Gazebo camera speed
blocks the work. It was **not** built or tested.

---

## Files and Commits

- `7b77e99` chore: add Gazebo Harmonic probe container image
- `3560fc1` feat: add Gazebo head-on probe world, launch and calibration
- `1d53867` feat: add per-robot Gazebo bridges and models for head-on loop
- `05728bb` fix: align Gazebo probe camera FOV with calibration generator
- `43a93c7` test: check Gazebo probe calibration against pinhole projection
- `f7c1a32` feat: add Gazebo ground-truth pose logger and goal scorer
- `829dc1c` docs: add Gazebo adoption gates plan
- `06d4567` chore: add reproducible Gazebo closed-loop run script
- `2789e25` fix: publish spawn-relative true-pose odometry in Gazebo probe
- `fbafa47` test: guard Gazebo odom relay against spawn mismatch
- `1d34876` feat: add four-robot Gazebo intersection probe world
- `037dbb6` test: check intersection goals against scenario yaml
- `0ab89ab` test: pin closed-loop guard and fix stale plan signature
- `93e98a8` fix: zero Gazebo lidar range noise to stop forward_stop crawl
- `d8e8bbb` refactor: reuse Isaac spin_in_thread in Gazebo watchdog
- Measurement scripts and logs are in `ros2_ws/log/probe/` (gitignored).
