# Yield Back-Out Obstacle Guard: Rule, Tests and Limits

**Prepared:** 2026-11-19

**Revision history:**

- Initial draft: a default-off M3 key that sweeps the yielder's back-out leg of a derived `yield` against declared static obstacles, with unit tests. Not validated live; replay not run.

---

## Scope

- **Branch:** `fix/yield-backout-obstacle-guard`, from `main` (`0f1111d`). Local commits only.
- **Owner approval:** 2026-11-15, extend obstacle checking "one manoeuvre at a time, each with its own config key, tests and historical replay; start with yield back-outs".
- **Origin:** the manoeuvre-coverage table in `docs/reports/2026-11-15-escort-obstacle-guard.md` section 8.2. That table lists "derived yield on a declared (non-dynamic) geometry: backup" as having no declared-box sweep.
- **Evidence grade:** unit tests only. **Not validated live.** No VM, no API call. **Replay not run** (section 5).

---

## 1. Rule

The new key is `grounding.yield_backout_obstacle_guard` (`GroundingParams`). It defaults to false and is left out of every params dump while false.

When the key is on, in derived mode with a scene geometry and at least one declared static obstacle, M3 sweeps the yielder's back-out leg of a derived `yield`. It uses the reverse guard's sweep and margin.

- **Leg start:** the yielder's snapshot position.
- **Leg length:** the dispatched `backup_distance_m`, after every existing clamp. Every candidate of a retreat selection shares that value, so a stage-2 letter cannot change it.
- **Leg direction:** the snapshot heading + π, the line M4's `backup_line_hold` holds. When dispatch states a backup line (`backup_facing_rad`, under `dynamic_scene_arms`), the sweep uses that line + π instead.
- **Test:** `escort_obstacles.segment_entry_m` against every declared box grown by `robot.half_width_m + retreat_box_margin_m` (`escort_obstacle_margin_m`), with the same start-inside rule. The new function is `escort_obstacles.backout_obstacle_hit`.

When the leg is blocked, the yield is refused in the feasibility gate's shape (`_wait_fan_out`). Every robot of the yield (`roles.robot_ids`) gets a `temporary_wait` with `requested_strategy: yield`. The reason reads `yield refused: <robot>'s back-out enters <obstacle> after <clear> m (backout_hits_obstacle:...)`. Because the reason opens with `yield refused:`, M5 withholds the fan-out (`yield_refusal_fan_out`), as it does every other refused yield.

The command carries the tag `yield=infeasible:backout_hits_obstacle:<robot>:<obstacle>:<clear m, 3 dp>`. The `yield=infeasible` prefix is already registered in `DEGRADATION_TAGS` (cause `infeasible_geometry`). Only a comment was added there.

The guard does not re-assign the yield to another robot. A swap would need the partner's own selection and sweep; this change does not build one.

## 2. Where it runs

The same predicate (`_yield_backout_obstacle_hit`) is called in three places, so the three cannot disagree on the scene the tests cover:

| Consumer | Call site | Effect of a hit |
|---|---|---|
| Dispatch | `_ground_derived`, the last check before the yield actions are built, after every existing reroute exit and the escort backstops | wait fan-out plus tag |
| Default plan | `_resolve_yield_outcome`, after `_derived_yield_degrades_to_reroute` returns None (`candidates[0].backup_m`) | `refusal_reason`, so `_yield_default_actions` gives every robot `wait` |
| Plan audit | `_plan_problems`, beside the reverse guard block | every `yield` leg fails with the refusal reason |

Other changes:

- M5's startup line gains ` yield_backout_obstacle_guard=True` only when the key is on (`orchestrator_node.py`).
- Overlay `config/grounding/yield_backout_obstacle_guard.fragment.yaml` sets the one key. No pinned grounding file was edited.

## 3. Tests

New file: `tests/unit/test_yield_backout_obstacle_guard.py`, 17 tests. The scene is the two-robot head-on from `test_command_grounder_derived.py`:

- robot_1 yields from (−0.3, 0.0), facing +x, and backs up 1.489 m along −x;
- a 0.1 m box at (−0.7, 0.0) is on that line, with its grown face 0.260 m behind robot_1;
- a box at (−0.7, 1.5) is off the line.

| Behaviour | Test |
|---|---|
| Key off: `False` and absent give the same command | `test_guard_false_grounds_the_same_command_as_guard_absent` |
| Key off: the blocked yield still dispatches | `test_guard_off_dispatches_the_blocked_yield` |
| Clear leg: unchanged with the key on | `test_clear_leg_dispatches_unchanged_when_guard_on`, `test_guard_without_obstacles_dispatches_unchanged` |
| Blocked leg: refused, tagged, withheld by M5 | `test_blocked_leg_refuses_the_yield_when_guard_on`, `test_blocked_leg_carries_the_backout_tag_when_guard_on`, `test_backout_tag_cause_is_infeasible_geometry`, `test_blocked_leg_refusal_is_withheld_by_m5` |
| Independent of the reverse and escort keys | `test_reverse_key_leaves_the_blocked_yield_dispatched`, `test_escort_key_alone_never_emits_the_backout_tag`, `test_yield_key_leaves_a_blocked_reverse_unchanged` |
| Plan audit and default plan agree with dispatch | `test_plan_verifier_flags_a_blocked_yield_leg_when_guard_on`, `test_plan_verifier_keeps_the_yield_plan_when_guard_off`, `test_default_plan_waits_every_robot_when_guard_on` |
| Params loading | `test_params_dump_omits_the_guard_when_off`, `test_params_dump_carries_the_guard_when_on`, `test_fragment_turns_on_only_the_guard_over_the_kit_grounding_file` |

Each file was run on its own:

| File | Result |
|---|---|
| `test_yield_backout_obstacle_guard.py` (new) | 17 passed |
| `test_reverse_obstacle_guard.py` | 29 passed |
| `test_escort_obstacle_guard.py` | 35 passed |
| `test_command_grounder_derived.py` (legacy-matrix digest pin) | 68 passed |
| `test_command_grounder.py` | 74 passed |
| `test_dynamic_grounding.py` | 65 passed |
| `test_junction_clear_grounding.py` | 78 passed |
| `test_m5_node_grounding.py` | 22 passed |

The full suite was not run (memory limit on the host).

## 4. Limits

**Not covered by this key:**

- the yielder's pull-off (sidestep) leg;
- the escort leg, which has its own key, `escort_obstacle_guard`;
- `junction_clear` recede legs and release-phase pull-offs;
- legacy-mode yields.

**Not built:** re-assigning the yield to a partner whose back-out is clear.

**Covered, but not tested:**

- the `junction_clear` cross phase and fallback yield, which reach `_ground_derived` and `_yield_default_actions`;
- the `backup_facing_rad` direction under `dynamic_scene_arms`;
- multi-passer yields.

**Inferred, not verified:**

- **M4's line on a declared geometry.** That M4 backs the yielder along its start heading there (`backup_line_hold`, as `grounding_view.backup_follows_retreat` describes). Without line hold, the 2026-11-15 report says the backup servos toward the odom spawn line. That could leave the robot off the swept line.
- **The plan audit's escort/park filter.** The audit calls `_resolve_yield_outcome` without `goal_references`, so its filter may keep a candidate that dispatch drops. In that case dispatch reroutes while the audit expects a refusal. The plan audit has the same gap today for the reroute verdict.
- **Box geometry.** The sweep uses square-cornered box growth, the same as the reverse guard. That growth is a known source of robot-level false positives (2026-11-15 report, section 8).

**No M4 backstop:** M4's backup still bypasses the collision monitor.

## 5. Historical Replay

**Replay not run.** `scripts/reverse_obstacle_replay.py` selects `reverse` decisions and reads M4/GT records for reverse legs. Adapting it to yields would mean a new selection, re-grounding with stage-2 labels, and GT windows for the backup leg. That does not fit in a few minutes, so it was not attempted. The read-only evidence at `vgu-vlm-swarm-evidence-2026-11-16` was not opened.

Before the key is enabled in any kit, a replay should re-ground every recorded derived yield on a scene with declared boxes, with the key off and on.
