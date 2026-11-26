# Gazebo Adoption Gates Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Prepared:** 2026-11-25

**Revision history:**

- Initial draft: three adoption gates after the 2026-11-19 feasibility probe.

**Goal:** Decide whether Gazebo Harmonic can replace Isaac Sim for further work by passing three gates: (1) Isaac-equivalent odometry, (2) one ground-truth-verified two-robot head-on resolution, (3) a measured four-robot real-time factor.

**Architecture:** All changes stay on the simulator side (`ros2_ws/src/swarm_simulation`, `docker/gazebo_probe`, `scripts/`). M1–M5 are not modified. Gazebo is made to meet the contract the stack already has with Isaac, instead of the stack being changed for Gazebo.

**Tech Stack:** Gazebo Harmonic, ROS 2 Jazzy (`ros_gz_bridge`), Nav2, Docker image `vgu-gz-probe:jazzy` on the Apple-silicon Mac (llvmpipe, no GPU), pytest.

**Spec:** `docs/reports/2026-11-19-gazebo-harmonic-feasibility.md` (Rev 3), sections "M1 Anomaly", "Ground Truth and Stage D Re-run", "Open Questions", "Next Steps If Gazebo Is Adopted". Earlier plan: `docs/superpowers/plans/2026-11-19-gazebo-harmonic-probe.md`.

**Correction to the chat answer of 2026-11-25:** gate 1 was described there as "fix M4 to accept true-pose odometry". This plan does **not** touch M4. M4's convention (odom frame = spawn pose, odom yaw 0 = spawn heading; `swarm_execution/crossing_chain.py:35-50`, `nav2_adapter.py:389-393, 679-687`) is shared with the Isaac path that every thesis number rests on. Isaac's `IsaacComputeOdometry` (`isaac/vgu_sim/ros_graphs.py:250-323`) already publishes a drift-free pose relative to the start, so a spawn-relative true-pose odometry in Gazebo is parity with Isaac, not a shortcut.

## Global Constraints

- Work in the worktree `/Users/tuanhdangdinh/Documents/vgu-vlm-swarm-gz` on local branch `exp/gazebo-harmonic-probe`. Do not push. Do not merge into `main` or any thesis branch.
- Do not modify `swarm_perception`, `swarm_orchestrator`, `swarm_execution`, `reasoning/`, or `isaac/`. If a gate seems to need a change there, stop and ask the owner.
- Every number is exploratory: never pooled or compared with thesis (Isaac) results. Label it so in every report table.
- Arrival is scored only by `scripts/gz_ground_truth_logger.py score` (Gazebo true pose). Never by Nav2 success, wheel odometry or M1.
- Mock VLM only (`backend mock`, `VGU_MOCK_DECISION_FILE`). No paid API calls, no cloud host.
- Camera `update_rate` 5 Hz (report stage B).
- Host memory rule: before any container run, free memory + swap headroom ≥ 2 GB (`vm_stat`, `sysctl vm.swapusage`); abort the run if it drops below during the run. Never run two closed-loop or RTF runs at the same time.
- Commits: Conventional Commits, subject < 72 chars, no body, no `Co-Authored-By` (CLAUDE.md overrides the harness default).
- Coding work goes to subagents; this session plans and reviews.
- Each landed task appends a dated entry to `docs/implementation_notes.md` (M6 section) per its maintenance rules.

## Review Focus

1. **Spawn yaw π (robot_2 head-on, robot_2/robot_4 intersection).** The broken probe patch failed exactly here; the relay must map world yaw π to odom yaw 0 at spawn. Pinned in Task 2.
2. **Yaw wrap-around.** World yaw near ±π minus spawn yaw π must land in (−π, π], not ±2π. Pinned in Task 2.
3. **Two writers of one TF edge.** If DiffDrive TF and the relay both publish `robot_N/odom → robot_N/base_footprint`, TF jumps between them. Pinned by the generator test in Task 2 and the TF check in Task 2 step 7.
4. **`stale_estimate` arrivals.** M5 can log an arrival 5 m from goal (report Open Question 1). Gate 2 ignores M5 arrival lines and scores by ground truth only. Enforced by the gate rule in Task 4.
5. **Memory exhaustion with four Nav2 stacks.** An OOM kill looks like a hang. Pinned by the preflight/abort in Task 5.

---

### Task 1: Commit a reproducible run recipe

The probe's run recipe lives only in the gitignored `ros2_ws/log/probe/` (`env.sh`, `rerun_start.sh`, `orchestrator_gz_mock.yaml`). Every later "run the loop" step uses the script this task commits.

**Files:**
- Create: `scripts/gz_closed_loop.sh`
- Create: `ros2_ws/src/swarm_simulation/config/gz_orchestrator_mock.yaml` (copy of `swarm_orchestrator/config/orchestrator.yaml` with only `reasoning_backend_id: mock` changed; header comment says so)
- Modify: `docker/gazebo_probe/Dockerfile` (confirm `requests` and `Pillow` are there; rebuild the image)

**Interfaces:**
- Produces: `scripts/gz_closed_loop.sh <run_dir> <step>` with steps `sim | gtlog | nav <robot_id> <x> <y> <yaw> [--map-server] | m4 <scenario> | m5 <mock_decision_json> <scenario> | rec <seconds> | score <goals_json>`, the same commands as `rerun_start.sh` but with `<run_dir>` instead of the hardcoded `$P`. Map path, `localization:=static` and `FASTRTPS_DEFAULT_PROFILES_FILE=/ws/config/dds/fastdds.xml` are env-overridable defaults. Each step writes `<run_dir>/<step>[_<robot_id>].log`.
- Produces: `scripts/gz_closed_loop.sh <run_dir> up <scenario>` starts all steps in the order sim → gtlog → nav (all robots) → rec → m4 → m5, with readiness waits (Nav2 `Managed nodes are active` in each nav log) instead of sleeps.

- [ ] **Step 1:** Read `ros2_ws/log/probe/{env.sh,rerun_start.sh,record.py,orchestrator_gz_mock.yaml}` and the stage D section of the report. List any step that was done by hand and is not in `rerun_start.sh`.
- [ ] **Step 2:** Write `scripts/gz_closed_loop.sh` and `gz_orchestrator_mock.yaml`. Move `record.py` into `ros2_ws/src/swarm_simulation/scripts/gz_record_scene_state.py` if the script needs it.
- [ ] **Step 3:** Rebuild the image: `docker build -t vgu-gz-probe:jazzy docker/gazebo_probe`. Expected: `python3 -c "import requests, PIL"` succeeds in the new image without pip installs at run time.
- [ ] **Step 4:** Smoke: `up head_on` for 120 s wall time, then stop. Expected: both nav logs show `Managed nodes are active`, `<run_dir>/gt.jsonl` has rows for `gz_burger_robot_1` and `gz_burger_robot_2`, the M5 log shows no import error. Stop every container afterwards and check with `docker ps` that none is left running.
- [ ] **Step 5:** Commit: `chore: add reproducible Gazebo closed-loop run script`

### Task 2: Spawn-relative true-pose odometry (gate 1)

**Files:**
- Create: `ros2_ws/src/swarm_simulation/scripts/gz_spawn_relative_odom.py`
- Modify: `ros2_ws/src/swarm_simulation/scripts/gz_make_robot_models.py` (DiffDrive odom/TF → unbridged `/{rid}/wheel_odom`, `/{rid}/wheel_tf`; append `OdometryPublisher` publishing world odometry on `/{rid}/world_odom`, with **no** `tf_topic` bridged)
- Regenerate: `ros2_ws/src/swarm_simulation/models/gz_burger_robot_{1,2}/model.sdf`
- Modify: `ros2_ws/src/swarm_simulation/launch/gz_head_on_probe.launch.py` (bridge `/{rid}/world_odom` instead of `/{rid}/odom` and `/{rid}/tf`; start one relay per robot with that robot's spawn pose; `ROBOT_IDS` and spawn poses become launch arguments, `robot_ids:=robot_1,robot_2`, `spawns:=-1.5,0,0;1.5,0,3.141592653589793`)
- Test: `tests/unit/test_gz_spawn_relative_odom.py`, `tests/unit/test_gz_make_robot_models.py`

**Interfaces:**
- Produces (pure, no rclpy import at module level): `world_to_spawn_frame(world: tuple[float, float, float], spawn: tuple[float, float, float]) -> tuple[float, float, float]`. Inputs and output are `(x, y, yaw)`, yaw in radians, output yaw wrapped to (−π, π]. Twist is body-frame and passes through unchanged.
- Produces (node, `main()`): subscribes `/{rid}/world_odom` (`nav_msgs/Odometry`), publishes `/{rid}/odom` with `header.frame_id = {rid}/odom`, `child_frame_id = {rid}/base_footprint`, and the same pose as a TF on `/tf`, both stamped with the incoming stamp. Parameters: `robot_id`, `spawn_x`, `spawn_y`, `spawn_yaw`.
- Consumes: the static `map → {rid}/odom` at the spawn pose that `nav2_robot.launch.py localization:=static` already publishes (unchanged).

- [ ] **Step 1: Verify the external API.** In the container, check the Harmonic `OdometryPublisher` parameters (`gz sdf -d`, or `strings` on `libgz-sim*-odometry-publisher-system.so`, or the gz-sim8 source). Record two facts in the report: (a) whether it publishes world pose (the probe measured yes), (b) what `xyz_offset`/`rpy_offset` do. If they can express a spawn-relative frame exactly, stop and ask the reviewer whether to drop the relay. Otherwise continue.
- [ ] **Step 2: Write failing tests** in `tests/unit/test_gz_spawn_relative_odom.py`:

```python
def test_world_to_spawn_frame_identity_at_spawn():
    assert world_to_spawn_frame((1.5, 0.0, math.pi), (1.5, 0.0, math.pi)) == pytest.approx((0.0, 0.0, 0.0))

def test_world_to_spawn_frame_forward_motion_yaw_pi():
    # robot_2 spawned facing -x moved 1 m forward
    assert world_to_spawn_frame((0.5, 0.0, math.pi), (1.5, 0.0, math.pi)) == pytest.approx((1.0, 0.0, 0.0))

def test_world_to_spawn_frame_lateral_left_yaw_pi():
    # left of a robot facing -x is world -y
    assert world_to_spawn_frame((1.5, -0.3, math.pi), (1.5, 0.0, math.pi)) == pytest.approx((0.0, 0.3, 0.0))

def test_world_to_spawn_frame_wraps_yaw():
    x, y, yaw = world_to_spawn_frame((1.5, 0.0, -math.pi + 0.1), (1.5, 0.0, math.pi))
    assert yaw == pytest.approx(0.1)

def test_world_to_spawn_frame_yaw_zero_spawn_is_translation():
    assert world_to_spawn_frame((-1.0, 0.2, 0.3), (-1.5, 0.0, 0.0)) == pytest.approx((0.5, 0.2, 0.3))
```

  Plus, in `tests/unit/test_gz_make_robot_models.py`, run `rewrite()` on a minimal stock-SDF fixture and assert: exactly one `OdometryPublisher`, its `<odom_topic>` is `/robot_2/world_odom`, DiffDrive's odom topic is `/robot_2/wheel_odom`, and no `<tf_topic>/robot_2/tf</tf_topic>` or `<tf_topic>/tf</tf_topic>` remains.
- [ ] **Step 3:** Run `pytest tests/unit/test_gz_spawn_relative_odom.py tests/unit/test_gz_make_robot_models.py -v`. Expected: FAIL (module or function missing).
- [ ] **Step 4:** Implement `world_to_spawn_frame` (rotate `(world − spawn)` by `−spawn_yaw`, yaw difference wrapped with `atan2(sin, cos)`), the node, the generator change and the launch change. Regenerate both model SDFs with the generator, not by hand.
- [ ] **Step 5:** Run the two test files plus `tests/unit/test_gz_ground_truth_logger.py tests/unit/test_gz_overhead_calibration.py`. Expected: all PASS.
- [ ] **Step 6: Sim check: wall push.** Repeat the report's wall-push test (robot nose-on into a barrier for about 20 s) and a free spin. Expected: `/robot_N/odom` pose, mapped through `map → odom`, agrees with `gt.jsonl` within 0.02 m and 0.02 rad, for both robots, including robot_2 at yaw π.
- [ ] **Step 7: Sim check: one TF writer.** `ros2 run tf2_ros tf2_echo robot_2/odom robot_2/base_footprint` for 10 s while driving. Expected: smooth values, no alternation between two sources; `ros2 topic info /robot_2/odom -v` shows exactly one publisher.
- [ ] **Step 8: Sim check: M4's frame convention.** Drive robot_2 (spawn yaw π) forward about 1 m with `ros2 topic pub` on `/robot_2/cmd_vel` (watchdog running, no holds). Expected: ground-truth x decreases by about 1 m, while `/robot_2/odom` x increases by about 1 m with y ≈ 0 and yaw ≈ 0. That is the frame M4 assumes. The 2026-11-19 patch failed here, because its odom x decreased.
- [ ] **Step 9:** Commit: `fix: publish spawn-relative true-pose odometry in Gazebo probe`

**Gate 1 passes** when steps 5–8 all hold.

### Task 3: Diagnose robot_1's reroute failure before any new run

The ground-truth re-run failed with robot_1's odometry only 0.23 m off, so gate 1 alone does not explain it. Use superpowers:systematic-debugging. No code change in this task unless the root cause is confirmed.

**Files:**
- Read: `ros2_ws/log/probe/rerun_{nav2_robot_1,m4,m5,sim}.log`, `rerun_gt.jsonl`, `rerun_perception.jsonl`, the five reroute decision artifacts (request ids in the report).
- Read: `ros2_ws/src/swarm_simulation/maps/warehouse_map_head_on_deadlock.yaml` and `.pgm`, `worlds/head_on_probe.sdf`, `config/nav2_params.yaml` (inflation, footprint).
- Output: a "Reroute failure root cause" section in the report (Task 6 writes it; this task produces its content).

- [ ] **Step 1:** Establish the facts at each reroute: robot_1's ground-truth pose, its map-frame pose per TF, M1's pose, and the exact planner error. Expected output: one table row per reroute request.
- [ ] **Step 2:** Test these hypotheses, each with a yes/no and the evidence:
  - (a) the start cell lies inside the inflated cost of the 0.55 m corridor (compare the costmap's inflation radius and footprint to the 0.275 m half-width);
  - (b) stale lidar marks of robot_2 left in robot_1's costmap;
  - (c) the Gazebo world's barrier positions differ from the map pgm;
  - (d) M3 stage 2 `no_candidates` is a separate cause (why no candidates?).
- [ ] **Step 3:** If a single root cause is confirmed and the fix is on the simulator side (world, map, Nav2 params under `swarm_simulation`), write it with a test where one is possible and commit (`fix: <cause>`). If the fix would be in M3/M4/M5 or in shared Nav2 params used by Isaac, stop and report to the owner.
- [ ] **Step 4:** Do not start Task 4 until this task has a confirmed cause or the owner has said to run anyway.

### Task 4: Ground-truth-verified two-robot resolution (gate 2)

**Pre-registered rule (fix before the first run; do not change after seeing results):**

- Scenario: head-on, spawns (−1.5, 0, 0) and (1.5, 0, π), goals (2.5, 0) and (−2.5, 0), mock decision `config/mock_decisions/head_on_yield.json`, `localization:=static`, camera 5 Hz.
- N = 5 runs, each 900 s wall-clock cap. Every run is reported, including aborted ones and their cause.
- Arrival: final ground-truth distance ≤ 0.35 m (`arrival_position_tolerance_m` in the config). The 0.25 m distance is reported alongside.
- **Gate 2 passes** if at least 1 of 5 runs has both robots arrived. The count k/5 is reported as is; no rate claim from 5 runs.
- **Stop rule:** if 0/5, report it. One further round (another N = 5) is allowed only after a new, confirmed root cause and a fix from Task 3's method. No tuning between runs within a round.

**Files:**
- Output: `ros2_ws/log/gate2/run_<k>/` (gitignored), the summary in the report via Task 6.

- [ ] **Step 1:** Preflight: memory rule; `docker ps` shows no leftover containers.
- [ ] **Step 2:** For k = 1..5: `scripts/gz_closed_loop.sh ros2_ws/log/gate2/run_<k> up head_on`; stop at the cap or when both robots' ground truth has been within 0.35 m of goal for 10 s; then `score`. Record per run: score JSON, number of triggers, request ids, strategies, final distances, RTF windows.
- [ ] **Step 3:** Stop all containers, check with `docker ps`.
- [ ] **Step 4:** Tabulate k/5 and the per-run outcomes. If a run fails, classify where it failed (trigger, grounding, dispatch, Nav2, other) from the logs.

### Task 5: Four-robot real-time factor (gate 3)

This measures speed only. It is not a port of the intersection scenario and does not run the closed loop.

**Proposed pass threshold (owner to confirm before Step 4):** RTF ≥ 0.28 with four robots during driving, which is the low end of the Isaac VM figure recorded in `isaac/config/scenarios/intersection_bottleneck.yaml` (0.28–0.31). Below it, Gazebo on this Mac is slower than the setup it replaces.

**Files:**
- Create: `ros2_ws/src/swarm_simulation/worlds/intersection_probe.sdf` (geometry from `isaac/config/scenarios/intersection_bottleneck.yaml`: rack blocks fill the four quadrants, free floor |y| < 0.6 and |x| < 0.6, no barrier; overhead camera as in `head_on_probe.sdf`)
- Create: marker textures `marker_3.png`, `marker_4.png` (same generator and dictionary `DICT_4X4_50` as markers 1 and 2)
- Regenerate: `models/gz_burger_robot_{3,4}` with `gz_make_robot_models.py`
- Map: existing `maps/warehouse_map_intersection_bottleneck.yaml`
- Modify: `gz_head_on_probe.launch.py` only through the `robot_ids`/`spawns`/`world` arguments from Task 2 (no new launch file unless the arguments cannot express it)

**Interfaces:**
- Consumes: `robot_ids`, `spawns`, `world` launch arguments (Task 2); `scripts/gz_closed_loop.sh` (Task 1).
- Spawns: robot_1 (−1.75, 0, 0), robot_2 (1.75, 0, π), robot_3 and robot_4 as in the scenario yaml.

- [ ] **Step 1:** Memory preflight. Estimate memory per Nav2 stack from the head-on run (`docker stats`). If four stacks plus Gazebo would leave < 2 GB headroom, stop and report the estimate instead of running.
- [ ] **Step 2:** Build the world and models. Check M1 detects all four markers at their spawns (static, 60 s): ≥ 95 % of frames per robot.
- [ ] **Step 3:** Start sim + four Nav2 stacks. Expected: four `Managed nodes are active`.
- [ ] **Step 4:** Send each robot a Nav2 goal 1 m along its own arm toward the centre (not through it, so no deadlock forms). Measure RTF with the probe's method (`ros2_ws/log/probe/rtf.py`) in three windows: idle with all stacks up, during driving, and with the camera subscriber off. Run the abort rule throughout.
- [ ] **Step 5:** Stop all containers, check with `docker ps`.
- [ ] **Step 6:** Commit the world, textures and models: `feat: add four-robot Gazebo intersection probe world`

**Gate 3 passes** when the driving-window RTF meets the owner-confirmed threshold.

### Task 6: Report Rev 4 and implementation notes

**Files:**
- Modify: `docs/reports/2026-11-19-gazebo-harmonic-feasibility.md` (Rev 4: Gate 1 result with the API facts from Task 2 step 1, Task 3 root cause, Gate 2 table with k/5, Gate 3 RTF table, a three-line verdict, and the exploratory-only banner unchanged). Follow `docs/standards/doc_style.md`.
- Modify: `docs/implementation_notes.md` (M6 section, dated 2026-11-25 or the landing date, newest first, links to the commits and the report).

- [ ] **Step 1:** Write Rev 4. Every number carries its run id and "exploratory".
- [ ] **Step 2:** Append the implementation-notes entry.
- [ ] **Step 3:** Commit: `docs: add Gazebo adoption gate results`
- [ ] **Step 4:** Report the three gate outcomes to the owner. Do not push.
