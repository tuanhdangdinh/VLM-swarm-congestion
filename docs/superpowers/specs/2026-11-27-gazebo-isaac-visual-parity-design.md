# Gazebo Worlds Generated From Isaac Scenario Config: Visual Parity Design

**Prepared:** 2026-11-27

**Revision history:**

- Initial draft (2026-11-27): approach 2 (generate worlds from Isaac config) chosen by the owner.

---

## Intent

The owner wants a real VLM to be able to look at Gazebo overhead frames in place of Isaac frames later. Today the Gazebo probe worlds share Isaac's geometry for the camera and corridor but not its look: a light 0.6-grey ground plane, no rack blocks in the head-on world, mid-grey TurtleBot3 meshes, and a slightly different barrier yellow. A VLM reading those frames sees a different scene from the one the thesis evaluated. The goal is for the raw Gazebo camera frame to look like the Isaac frame, measured in pixels, and for every scenario world to stay in sync with its Isaac yaml without hand edits.

Real-VLM runs on Gazebo are **not** part of this work. The standing rule is mock VLM only; a real-VLM A/B on paired Isaac/Gazebo frames is a follow-up that needs a separate owner approval (API cost).

## Goals

1. A generator script that reads an Isaac scenario yaml plus `WarehouseConfig` and writes the Gazebo world SDF for it: floor, perimeter walls, rack quadrants (with `rack_clearance` remnants when set), `aisle_barrier`, and `static_obstacles`.
2. Materials and lighting calibrated once against real Isaac frames, so per-region mean colours match within a fixed tolerance.
3. Robot bodies rendered dark like Isaac's robots; the ArUco marker plane unchanged.
4. `head_on_probe.sdf` and `intersection_probe.sdf` regenerated from `head_on_deadlock.yaml` and `intersection_bottleneck.yaml` and checked in.
5. Behavioural re-baseline: gate 2 re-run on the new head-on world, since the lidar now sees racks and walls.

## Non-goals

- Real-VLM calls of any kind.
- `timed_obstacles` (they appear and vanish at run time in Isaac; Gazebo would need a spawn/delete service). Both target scenarios have `timed_obstacles: []`. The generator refuses a yaml with non-empty `timed_obstacles`.
- `loop_map` scenarios. The generator refuses them.
- Matching the Isaac robot's shape. The Gazebo robot stays the TurtleBot3 Burger mesh; only its colour changes. Shape is a known residual difference.
- Isaac's `LoadingZones`: `warehouse_builder._build_loading_zones` defines meshes with no points, so they render nothing. Nothing to reproduce.

## Anti-goals

- Any edit under `isaac/`, `swarm_perception/`, `swarm_orchestrator/`, `swarm_execution/`, `reasoning/`, or the shared `ros2_ws/src/swarm_simulation/config/nav2_params.yaml`.
- Breaking the camera model: the overhead camera pose (`0 0 3.0 0 π/2 π/2`), image size 1280×960, FOV, and the M1 calibration must not change. M1 must still detect every marker.
- Pooling any Gazebo number with the Isaac thesis results.
- Post-processing frames to fake the colours (rejected approach 3).

## Constraints

- The generator runs on the host in the dev venv, not in the probe container. It imports `isaac/vgu_sim/config.py` read-only. That module is pure Pydantic (no `pxr` at import time).
- The generated SDF files are checked in. A unit test regenerates each one and asserts byte-equality with the checked-in file, so drift fails CI.
- Existing tests stay green, in particular `tests/unit/test_gz_scenario_consistency.py` and `tests/unit/test_gz_overhead_calibration.py`.
- Gazebo Harmonic on llvmpipe (`--cpus=6`). RTF is already low: the four-robot intersection drove at about 0.176 in gate 3. A new world must not lower RTF by more than 10% against its old world. Measure it as an A/B in one container session: the old world (from git) and the new one, robots idle, camera on, three windows each, `/clock`-based `ros2_ws/log/probe/rtf.py`.
- Edit files with Python, not BSD `sed -i`.

## Approaches

1. **Hand-edit the two SDF files.** Fastest. Every new scenario or obstacle variant is another hand edit, and the worlds drift from Isaac. Rejected.
2. **Generate the world from Isaac config (chosen by the owner).** One script owns the mapping from scenario yaml to SDF, the same pattern as `gz_make_robot_models.py` for robots. Colours and light are calibrated once and shared by every scenario. Costs somewhat more than option 1.
3. **Recolour Gazebo frames before M1.** Cheapest, but shading, shadows and robot shape stay wrong, and it puts a new node into the perception path the VLM reads from. Rejected.

## Design

### Generator

- New script `ros2_ws/src/swarm_simulation/scripts/gz_make_world.py`, CLI: `gz_make_world.py <scenario.yaml> <out.sdf>`.
- Pure function `build_world_sdf(scenario: ScenarioConfig, warehouse: WarehouseConfig, look: WorldLook) -> str`, unit-tested without Gazebo.
- Geometry sources:
  - Floor: the 12×8 m warehouse footprint, plus a margin so the camera never sees past the floor edge.
  - Walls: 0.1 m thick, 1.2 m high, positions as in `warehouse_builder._build_walls`.
  - Racks: `rack_quadrant_rects`, or `rack_clearance_remnants` when `rack_clearance` is set, height 0.9.
  - Barrier: from `aisle_barrier`, as the current hand-written world places it (2.0 × 0.325 × 0.9 at y = ±0.4375 for head-on).
  - Static obstacles: box size and pose from `static_obstacles`.
- Non-scenario parts (physics and sensor plugins, robot `<include>` blocks with spawn poses from the yaml, marker planes, overhead camera) come from the generator too, so one file owns the whole world. Their current values are copied verbatim from today's `head_on_probe.sdf` and `intersection_probe.sdf`.
- Before checking anything in, the regenerated worlds must match today's hand-written geometry where both define it (barriers, intersection racks, robot spawns, camera). A one-off diff in the implementation report shows this.

### Look (materials and lighting)

- A small `WorldLook` Pydantic model holds the calibrated values: floor, rack, wall, barrier, static-obstacle and robot-body RGB; ambient level; light type, direction and intensity; shadows on or off.
- The values live in one YAML next to the script (`config/gz_world_look.yaml`). They are not scattered as literals through the generator.
- Starting values: barrier (1.0, 0.82, 0.0) and static box (0.5, 0.5, 0.5) from `scenario_builder.py`. Floor, racks and walls have no authored colour in Isaac (USD default under a dome light of intensity 500), so their values come only from calibration.
- Robot body colour: set by `gz_make_robot_models.py` through a new material substitution on the burger visuals, with its own unit test. The marker plane keeps its emissive white.

### Calibration

- Reference frames: the 10 Isaac head-on frames in `data/experiments/2026-09-25-frame-replay/images/down640_*.png`. These are annotated 640×480 downscales. M1 overlay pixels (pure red boxes and text) are masked out before measuring.
- No Isaac host exists, so no new Isaac frames can be captured. The intersection world uses the head-on calibration unchanged. Isaac builds both scenes from the same warehouse and lighting code, so the same materials apply.
- Regions: floor (aisle), rack top, barrier top, robot body. Each region is defined in world coordinates and projected into the image with the existing Gazebo camera calibration. The same world regions are measured in the Isaac frames.
- A script `gz_compare_look.py <isaac.png> <gazebo.png>` downscales the Gazebo frame to 640×480 and reports mean RGB per region.
- **Pass:** every region's mean differs from Isaac's by at most 12 levels (of 255) per channel. Plus a side-by-side PNG for a human check.
- The calibration loop (edit `gz_world_look.yaml` → regenerate → capture one Gazebo frame → compare) runs in the probe container.

### Validation

1. Unit tests: generator geometry (rack rects, barrier, obstacles, refusal of `timed_obstacles` and `loop_map`), the drift test, and the robot material substitution.
2. Colour pass on head-on (criterion above), plus a side-by-side PNG for intersection.
3. M1 detects all robots in a Gazebo frame from each regenerated world.
4. RTF A/B per world: new world within 10% of its old world (see Constraints).
5. Gate 2 re-run (5 runs, same protocol as before) on the new head-on world. The result is recorded as a new Gazebo baseline, not compared with the earlier 3/5.
6. Results go into `docs/reports/2026-11-19-gazebo-harmonic-feasibility.md` (new Rev section) and `docs/implementation_notes.md`.

## Settled Questions

Answered from the project:

- **Nav2 map.** The probe already loads the per-scenario Isaac maps (`maps/warehouse_map_head_on_deadlock.yaml`, `maps/warehouse_map_intersection_bottleneck.yaml`, chosen in `scripts/gz_closed_loop.sh`). Those maps already contain the rack quadrants and the barrier, so the map does not change. Only the Gazebo lidar newly sees the racks.
- **Head-on rack set.** `head_on_deadlock.yaml` has no `rack_clearance`, so the world gets the four full quadrants. Spawns are at (±1.5, 0) on the aisle centreline, clear of the racks.
- **Camera model.** The Gazebo overhead camera was set up to Isaac's pose and FOV at 1280×960. The 640×480 reference frames are 2× downscales of the same 4:3 view. The builder confirms alignment first: rack-edge lines projected from world coordinates must land on the visible rack edges in a reference frame, within 3 px at 640×480. If they miss, stop and report.
- **`test_gz_scenario_consistency.py`.** It checks robot spawns and marker textures, not scenery. It must pass **unmodified**.

Calls made by the designer (the owner can override):

- **Colour pass priority and stop rule.** Regions are calibrated in this order: floor, rack top, barrier, robot body. The calibration loop gets at most 6 iterations. If the 12-level pass is still not met, stop. Report each region's residual and the side-by-side PNG. Do not widen the tolerance.
- **Robot-body colour fallback.** If fewer than 3 reference frames show an unobstructed robot body of at least 50 pixels, use near-black (0.05, 0.05, 0.05) and record it as unmeasured.
- **Gate 2 does not block check-in.** It is a re-baseline. If the result is worse than the earlier 3/5, report it with a first look at the cause. Do not tune Nav2 and do not add per-world Nav2 overrides in this work.
- **The yaml is authoritative.** Where the generated output disagrees with today's hand-written world, the Isaac yaml wins. Every difference goes into the implementation report.

## Left to the builder

- Exact Gazebo light setup that reaches the colour pass (ambient vs directional mix, shadows).
- Floor margin size, as long as the camera never sees past the edge.
- Whether the drift test calls the script as a subprocess or calls `build_world_sdf` directly.
- How the regions are encoded in `gz_compare_look.py`.
