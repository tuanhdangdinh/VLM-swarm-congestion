# Yield Back-Out Obstacle Guard: Rule, Tests and Limits

**Prepared:** 2026-11-19

**Revision history:**

- Initial draft: a default-off M3 key that sweeps the yielder's back-out leg of a derived `yield` against declared static obstacles, with unit tests, a key-off parity pin against `main` and an offline re-grounding replay. Not validated live.

---

## Scope

- **Branch:** `fix/yield-backout-obstacle-guard`, from `main` (`0f1111d`). Local commits only.
- **Owner approval:** 2026-11-15, extend obstacle checking "one manoeuvre at a time, each with its own config key, tests and historical replay; start with yield back-outs".
- **Origin:** the manoeuvre-coverage table in `docs/reports/2026-11-15-escort-obstacle-guard.md` section 8.2. That table lists "derived yield on a declared (non-dynamic) geometry: backup" as having no declared-box sweep.
- **Evidence grade:** unit tests and an offline re-grounding replay (section 5). **Not validated live.** No VM, no API call.

---

## 1. Rule

The new key is `grounding.yield_backout_obstacle_guard` (`GroundingParams`). It defaults to false and is left out of every params dump while false.

When the key is on, in derived mode with a scene geometry and at least one declared static obstacle, M3 sweeps the yielder's back-out leg of a derived `yield`. It uses the reverse guard's sweep and margin.

- **Leg start:** the yielder's snapshot position.
- **Leg length:** the dispatched `backup_distance_m`, after every existing clamp. Every candidate of a retreat selection shares that value, so a stage-2 letter cannot change it.
- **Leg direction:** the snapshot heading + π. When dispatch states a backup line (`backup_facing_rad`, under `dynamic_scene_arms`), the sweep uses that line + π instead.
  - Under `dynamic_scene_arms`, `apply_backup_line_hold` marks the yield `backup_line_hold: true`, and M4 holds the straight line through its start pose (`command_bus_node.py`, verified by code reading).
  - On a declared geometry (`dynamic_scene_arms` off) there is no line hold: M4's default backup servos toward the odom y = 0 spawn line (`grounding_view.apply_backup_line_hold` docstring and `command_bus_node.py`, verified by code reading). The straight θ + π leg is then an approximation. It is exact only when the yielder sits on its spawn line, facing its spawn heading (section 4).
- **Test:** `escort_obstacles.segment_entry_m` against every declared box grown by `robot.half_width_m + retreat_box_margin_m` (`escort_obstacle_margin_m`), with the same start-inside rule. The new function is `escort_obstacles.backout_obstacle_hit`.

When the leg is blocked, the yield is refused in the feasibility gate's shape (`_wait_fan_out`). Every robot of the yield (`roles.robot_ids`) gets a `temporary_wait` with `requested_strategy: yield`. The reason reads `yield refused: <robot>'s back-out enters <obstacle> after <clear> m (backout_hits_obstacle:...)`. Because the reason opens with `yield refused:`, M5 withholds the fan-out (`yield_refusal_fan_out`), as it does every other refused yield.

The command carries the tag `yield=infeasible:backout_hits_obstacle:<robot>:<obstacle>:<clear m, 3 dp>`. The `yield=infeasible` prefix is already registered in `DEGRADATION_TAGS` (cause `infeasible_geometry`). Only a comment was added there.

Tag and reason consumers checked (by `grep`):

- `grounding_provenance.yield_refusal_fan_out` and `summarize_yield_grounding` key on the `yield refused:` reason, so the fan-out is withheld (tested).
- `empty_reroute_fallback` matches only reroutes, so it does not fire.
- `reasoning_pipeline._DEGRADATION_PHRASES` maps the `yield=infeasible:` prefix to "no retreat fit the scene geometry".
- `scripts/s1b_episode_stats.py:71` and `scripts/strategy_regret.py:693` bucket the tag by its `yield=infeasible` prefix.
- The regex in `scripts/s1b_guard_counterfactual.py:61` (`yield=infeasible:yield refused: ...`) does not match the new tag.

The guard does not re-assign the yield to another robot. A swap would need the partner's own selection and sweep; this change does not build one.

## 2. Where it runs

The same predicate (`_yield_backout_obstacle_hit`) is called in three places, so the three cannot disagree on the scene the tests cover:

| Consumer | Call site | Effect of a hit |
|---|---|---|
| Dispatch | `_ground_derived`, the last check before the yield actions are built, after every existing reroute exit and the escort backstops | wait fan-out plus tag |
| Default plan | `_resolve_yield_outcome`, after `_derived_yield_degrades_to_reroute` returns None (`candidates[0].backup_m`) | `refusal_reason`, so `_yield_default_actions` gives every robot `wait` |
| Plan audit | `_plan_problems`, beside the reverse guard block | every `yield` leg fails with the refusal reason |

Other changes:

- M5's startup line gains ` yield_backout_obstacle_guard=True` only when the key is on (`orchestrator_node.py`; test `test_startup_logs_the_yield_backout_obstacle_guard_when_on` in `tests/unit/test_m5_node_grounding.py`).
- The README key table lists the new key.
- `scripts/yield_backout_obstacle_replay.py` is the replay (section 5).
- Overlay `config/grounding/yield_backout_obstacle_guard.fragment.yaml` sets the one key. No pinned grounding file was edited.

## 3. Tests

New file: `tests/unit/test_yield_backout_obstacle_guard.py`, 19 tests. The scene is the two-robot head-on from `test_command_grounder_derived.py`:

- robot_1 yields from (−0.3, 0.0), facing +x, and backs up 1.489 m along −x;
- a 0.1 m box at (−0.7, 0.0) is on that line, with its grown face 0.260 m behind robot_1;
- a box at (−0.7, 1.5) is off the line.

| Behaviour | Test |
|---|---|
| Key off: output identical to `main` (`0f1111d`): sha256 of the command for the on-line, off-line and no-obstacle sets, and of the plan verifier's output, computed on `main` and pinned | `test_guard_off_command_matches_main_for_every_obstacle_set`, `test_guard_off_plan_verifier_matches_main` |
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
| `test_yield_backout_obstacle_guard.py` (new) | 19 passed |
| `test_reverse_obstacle_guard.py` | 29 passed |
| `test_escort_obstacle_guard.py` | 35 passed |
| `test_command_grounder_derived.py` (its digest pin covers legacy mode only, which never reaches the guard) | 68 passed |
| `test_command_grounder.py` | 74 passed |
| `test_dynamic_grounding.py` | 65 passed |
| `test_junction_clear_grounding.py` | 78 passed |
| `test_m5_node_grounding.py` (one new startup-line test) | 23 passed |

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

- **M4's path on a declared geometry.** Without line hold, M4 servos toward the odom spawn line (section 1). How far the real path leaves the swept θ + π line has not been measured. A yielder off its spawn line or heading can curve into a box the sweep misses, or away from one it flags.
- **The plan audit's escort/park filter.** The new `_plan_problems` block calls `_resolve_yield_outcome` without `goal_references`; `_plan_problems` does not receive them. With `escort_park_clearance` on, the audit's filter can then keep a candidate that dispatch drops. In that case dispatch reroutes while the audit expects a refusal. This gap is new to this block: `_plan_dispatch_outcome` does pass `goal_references`.
- **Box geometry.** The sweep uses square-cornered box growth, the same as the reverse guard. That growth is a known source of robot-level false positives (2026-11-15 report, section 8).

**No M4 backstop:** M4's backup still bypasses the collision monitor.

## 5. Historical Replay

**Script:** `scripts/yield_backout_obstacle_replay.py`, a re-grounding-only sibling of `scripts/escort_obstacle_replay.py`. It reads no M4 or GT records. For each recorded derived yield (strategy `yield`, `convoy` or `priority_override`, with a dispatched `yield` action), it re-grounds the stored decision on this tree twice: key off, which must reproduce the live yield action, and key on, which gives the verdict.

**Input:** read-only, `/Users/tuanhdangdinh/Documents/vgu-vlm-swarm-evidence-2026-11-16`. It covers all 218 bundles whose `orchestrator.overlaid.yaml` declares a static obstacle (from 279 bundles). Run on 2026-11-19 in one process; it took a few seconds.

| Result | Rows |
|---|---|
| Derived yields replayed | 48, in 32 bundles. Three rows are the demo package's copies of `hoD_t01_a1` `f40c0537` and `m5D_t01_a1` `03bba450` and `a15f3fc5`, so 45 are unique. |
| On a declared (non-dynamic) geometry | 2 rows, both `hoD_t01_a1` `f40c0537` and its copy. robot_2's backup is 1.312 m. |
| Under a dynamic-arms view | 46 rows |
| Key off reproduces the live yield action | 26. The other 22 differ: October `s1b_E3`–`E17`, `s1a_A1`–`A3r` and `s1r_E1`. The cause was not investigated; later grounding changes are inferred. |
| Changed by the key on | **0**. Every row is `unchanged`. |

**Reading:** no recorded derived yield would have been refused. Only one unique decision runs on a declared geometry, the case this guard targets, so the replay says little about false positives or catches there. The 22 non-reproduced rows only show that today's grounder, key on or off, sweeps clear.

Before the key is enabled in any kit, run a live or scripted validation take on a declared-geometry scene with a box behind the yielder.

## Known limits found in review (2026-11-19)

**Do not enable `yield_backout_obstacle_guard` in a scored or live run until the owner has reviewed this branch, including the fix below.**

**Plan audit missed aliased yields (reproduced, fixed 2026-11-19).** With the key on, a strategy that dispatch resolves into a yield (`priority_override`; by code reading also `convoy` and the `junction_clear` no-candidates fallback) is refused by dispatch: two `temporary_wait` actions with tag `yield=infeasible:backout_hits_obstacle:robot_1:obstacle_9:0.260`. The plan-audit block in `_plan_problems` was gated on `decision.strategy == "yield"`, so `verify_and_repair_plan` returned the model's yield/cross plan verbatim and `plan_matches_dispatch` was False. Fix: `_plan_problems` and `_repair_plan` take an optional keyword `priorities` (default None), which `verify_and_repair_plan` forwards. Only when the key is on, the audit block resolves the decision with `resolve_strategy_alias` (on the grounding view's decision and geometry, as `_plan_dispatch_outcome` does) and runs the same `_resolve_yield_outcome` / `_yield_backout_obstacle_hit` predicate on the alias-resolved yield, so every yield leg fails with the back-out refusal reason. With the key off the block is skipped, as before; a non-aliased yield resolves to itself. Tests: `test_plan_audit_agrees_with_dispatch_for_aliased_yield_when_guard_on` (xfail removed, passes), `test_plan_audit_refuses_aliased_yield_for_the_backout_hit_when_guard_on`, `test_non_aliased_yield_audit_ignores_priorities_when_guard_on`; the sha256 key-off pins pass unchanged.

**Still open after the fix:**

Review offered two routes: thread `priorities` and `goal_references` into `_plan_problems`, or widen `_plan_yield_verdict` / `_plan_dispatch_outcome` beyond the swap + footprint domain. The fix takes the first route for `priorities` only.

- **`convoy`.** Same code path, but not tested: on this branch, dispatch of a `convoy` decision in the test scene gives `strategy=unsupported:convoy` with two waits (checked with the key on). The frame has no goals, and `convoy` needs a platoon of at least two robots plus the yielder. That `main` behaves the same is inferred, not run.
- **Aliased plan without a `yield` leg.** Checked: a `priority_override` plan `robot_2: cross`, `robot_1: wait` is repaired to two waits and `plan_matches_dispatch` holds.
- **Candidate-option probes (re-checked 2026-11-19, no code change).** The earlier note here was wrong ("a `priority_override` probe still skips the guard"; "a `convoy` probe now goes through alias resolution"). `derive_candidate_options` builds probe decisions (`_probe_decision`) only with the strategies `yield`, `junction_clear`, `reverse`, `temporary_wait` and `reroute`. It never probes `priority_override` or `convoy`. `resolve_strategy_alias` returns None for any strategy other than those two, so in `_plan_problems` the back-out block runs on the probe decision itself, with or without `priorities`. Passing `priorities` through `_probe_flags` would change no probe result with the key on or off, so it was not added. The priorities do exist near the call site: `orchestrator_node.py` builds them with `registry_priorities(config.initial_tasks)`, but `build_candidate_options` in `reasoning_pipeline.py` does not take them today. What remains is a design gap, not a missing argument. The options block does not depend on strategy, and the per-robot `yield` option probes only the pair (robot, nearest other robot). A `priority_override` decision makes the lower-priority involved robot the yielder, so when that pair is not the nearest-partner pair, the options block and dispatch can still disagree. This is inferred from reading the code; no test pins it.
- **`junction_clear` no-candidates fallback.** Not checked; the audit block keys on yield legs and alias resolution only.
- **`goal_references`** is still not passed to `_resolve_yield_outcome` in the audit block; see "Other limits".
- **Alias order.** Dispatch resolves the alias before the grounding view; the audit resolves it on the view's decision and geometry, like `_plan_dispatch_outcome`. Inferred equal for a declared geometry; not checked on a dynamic view.

**Other limits:**

- **`goal_references` omission in the audit block.** Plausible from code, not reproduced in a 13x13 grid search.
- **Candidate choice.** Dispatch checks the model-chosen candidate; the audit helpers use `candidates[0]`. The back-out distance is the same (read from code).
- **Offline refusal classes.** `benchmarks/vlm_bench/grounder_offline.py` `_CLASS_RE` will split offline refusal classes per robot, obstacle and distance for the new reason text.
- **Merge with `fix/reverse-guard-shorten`.** Conflicts in four files (`maneuver_geometry.py`, `orchestrator_node.py`, `test_m5_node_grounding.py`, `docs/implementation_notes.md`), all both-sides-added; resolve by keeping both. A merged tree has not been test-run.
