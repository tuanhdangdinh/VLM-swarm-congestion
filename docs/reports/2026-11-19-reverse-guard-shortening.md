# Reverse Guard Shortening: Rule, Tests and Offline Replay

**Prepared:** 2026-11-19

**Revision history:**

- Initial draft: the default-off shortening of blocked `reverse` backup legs under the reverse obstacle guard (owner-approved 2026-11-15), its unit tests, and an offline replay. Not validated live.

---

## Scope

- **Branch:** `fix/reverse-guard-shorten`, based on local `main` `0f1111d`. Local commits only.
- **Change:** M3 grounding (`reasoning/rag/command_grounder.py`, `reasoning/rag/maneuver_geometry.py`). M5 gets one startup-line suffix. M4 is untouched.
- **Evidence grade:** unit tests and an offline re-grounding replay of recorded decisions. **No live run. Not validated live.**
- **Owner approval (2026-11-15):** "shorten instead of always refusing, only when remaining clearance allows a useful and safe manoeuvre; define and test a minimum useful reverse distance; keep strict refusal as fallback"; "logs must explicitly distinguish refused from executed reverse".
- **Predecessor:** `docs/reports/2026-11-15-escort-obstacle-guard.md` section 8 (the guard; 8.8 lists shortening as an open option).

---

## 1. Finding First: `clear_m` Is Not a Safe Stopping Distance

`ReverseObstacleHit.clear_m` is the distance the robot's centre can travel before entering the declared box grown by `robot.half_width_m + retreat_box_margin_m` (0.09 + 0.05 = 0.14 m in the S1b floors). It comes from `escort_obstacles.segment_entry_m`, so the margin is already included. A leg cut to exactly `clear_m` ends with its centre on the grown face.

The predecessor report's ground-truth table (§8.5) shows that this point is about where the bodies actually touched:

| Command / robot | `clear_m` | GT (distance moved from handover; min footprint gap) |
|---|---|---|
| E12 `d374802a` r2 | 1.267 | COMPLETED 1.260, gap −0.0015 (contact) |
| E17 `9cf93ebe` r2 | 0.584 | FAILED (pinned) after 0.578, gap −0.0001 |
| E13 `ea23b1a7` r1 | 0.539 | FAILED (pinned) after 0.550, gap 0.000 |
| E6 `93100ae3` r3 | 0.727 | FAILED (pinned) after 0.743, gap 0.000 |

So cutting at `clear_m` would have dispatched legs that end at, or past, the recorded contact. Likely causes, inferred but not verified:

- the snapshot pose differs from the pose at M4's handover (the GT "moved" figure starts at the handover pose);
- the TurtleBot3 chassis extends 0.102 m behind `base_link` (`isaac/vgu_sim/contact_geometry.py`, chassis box centred at x −0.032, half-length 0.070), which is more than `half_width_m` (0.09);
- odometry and heading drift during the backup.

For this reason the rule takes a **back-off** off `clear_m` before it tests the minimum (section 2). The sweep remains a sound refuse/admit test, but its entry point should not be used as a stopping distance without that back-off.

---

## 2. The Rule

Keys in `GroundingParams` (`reasoning/rag/maneuver_geometry.py`). All of them are kept out of every params dump unless `reverse_obstacle_shorten` is true:

| Key | Default | Meaning |
|---|---|---|
| `reverse_obstacle_shorten` | `false` | Turns shortening on. Read only when `reverse_obstacle_guard` is true (derived mode, scene geometry, declared boxes). |
| `reverse_min_useful_m` | `0.5` | Shortest cut leg worth dispatching. |
| `reverse_shorten_backoff_m` | `0.1` | Taken off `clear_m` before the minimum test. |

With both the guard and shortening on, for one `reverse` decision:

1. The guard builds each involved robot's leg exactly as before: snapshot pose, heading θ+π, the fixed 1.3 m after the tracked-band clamp. It sweeps the legs with `reverse_obstacle_hits`.
2. For every blocked leg, the cut is `floor_mm(clear_m − reverse_shorten_backoff_m)`. Flooring, rather than rounding, means the cut never ends past the tested point.
3. If any cut is below `reverse_min_useful_m`, the whole reverse is refused exactly as under the guard alone: the same 8 s wait fan-out, the same `reverse=infeasible:reverse_hits_obstacle:...` tags and the same hits. A `clear_m` of 0.0 (the robot starts inside and heads deeper) always lands here.
4. Otherwise the cut legs, with the unblocked legs unchanged, are swept again with the same function. Any hit falls back to step 3's refusal. Dispatch then re-sweeps the legs it actually emits, again falling back to refusal on a hit; this is never expected to fire.
5. Each cut leg's `backup_distance_m` is rewritten and tagged `reverse=shortened:<robot>:<obstacle>:<from m>-><to m>`, for example `reverse=shortened:robot_2:obstacle_5:1.3->1.167`.

One helper (`command_grounder._reverse_obstacle_verdict`) decides for dispatch, the default plan (`_derive_default_plan`) and the plan audit (`_plan_problems`). The two plan paths read only the "refused" part, through the unchanged `_reverse_obstacle_refusal` wrapper, so a shortened reverse keeps its `reverse` legs in all three. Plan legs carry no distance, so the cut distance lives only in the dispatched command.

### 2.1 Minimum Useful Distance: 0.5 m (Implementer's Choice, Needs Owner Confirmation)

- 0.5 m is the default floor of `backup_band_m`, the shortest backup derived grounding ever dispatches for a yield.
- It is above the 0.45 m safety radius (`min_distance_m`, M4's latch), so one robot's backup alone moves it out of a nose-to-nose latch distance.
- It is above `MIN_BACKUP_M` (0.3 m), the legacy floor under which "the reverse does not open the aisle at all". That floor is necessary but not sufficient.
- **Consequence:** at 0.3 m the motivating leg, `95066420` robot_4 (`clear_m` 0.305), would have been dispatched. At 0.5 m it stays refused. That leg came within 5.5 mm of `obstacle_1` live.

### 2.2 Back-Off: 0.1 m (Implementer's Choice, Needs Owner Confirmation)

- On the four legs in section 1, contact happened between about 0.02 m before and 0.02 m after `clear_m`.
- 0.1 m restores the 0.05 m declared margin over that spread, with some slack.
- This is a judgement from four data points, not a derived bound. **Do not enable live until the owner confirms both values.**

---

## 3. Logs: Refused, Shortened and Unmodified Reverses

| Outcome | Actions | Tags |
|---|---|---|
| Unmodified | `reverse` ×n | no reverse-guard tag |
| Shortened | `reverse` ×n, cut `backup_distance_m` | one `reverse=shortened:...` per cut leg |
| Refused | `temporary_wait` ×n (`requested_strategy: reverse`) | one `reverse=infeasible:reverse_hits_obstacle:...` per blocked leg |

Consumers checked:

- `DEGRADATION_TAGS` registers `reverse=shortened` with cause `None` (provenance, like `reverse=clamped_tracked_band`), so `degradation_cause` does not raise.
- The `reverse=shortened` tag shares no prefix with `reverse=infeasible` and does not contain `reverse_hits_obstacle`. The following therefore read a shortened reverse as executed (tested):
  - `plan_dispatch_mismatch._REFUSAL_PREFIXES` and `reverse_dispatch` (M5's `reverse executed` / `reverse refused` lines);
  - `cluster_options.executed_key` (tested);
  - `benchmarks/vlm_bench/variants/grounding_first.py`, which uses the same prefix test (not tested);
  - M5's failure-explanation phrases in `reasoning_pipeline._DEGRADATION_PHRASES` (no phrase, by design; not tested).
- `reverse_dispatch` and M5's `reverse executed` line do not mention the shortening; the tag in the command's `degradations` is the record.
- M5's startup line gains ` reverse_obstacle_shorten=True reverse_min_useful_m=<m> reverse_shorten_backoff_m=<m>` only when shortening is on, so every key-off startup line is unchanged. It is printed even if the guard is off, in which case shortening is inert.

---

## 4. Config

- `config/grounding/reverse_obstacle_shorten.fragment.yaml` sets the three keys. It is inert alone, so a kit merges it together with `reverse_obstacle_guard.fragment.yaml`. No pinned grounding file is edited.

---

## 5. Tests

`tests/unit/test_reverse_guard_shortening.py` (31 cases) uses the existing fixture cases from `tests/unit/test_reverse_obstacle_guard.py`:

- `e12_d374802a`: robot_2 clears 1.267 m, robot_4 is clear.
- `m5v_95066420`: robot_4 clears 0.305 m, robot_5 0.844 m.
- `m5v_b07a700f`: all legs clear.

| Group | What it checks |
|---|---|
| Key off | The command is identical to guard-only for all three cases, even with other shortening keys set. Shortening without the guard is identical to no guard. Legacy mode ignores it. |
| Rule | `d374802a` r2 cut to 1.167 (1.267 with back-off 0). Refused (equal to guard-only) when the minimum is 1.3. `95066420` refused at 0.5 because one leg is unrepairable, even though r5 could be cut. With minimum 0.3 and back-off 0.1, refused because the back-off takes r4 below the minimum. With minimum 0.3 and back-off 0, both legs cut (0.305, 0.843). A clear reverse is unchanged. |
| Safety | The cut legs re-swept with `reverse_obstacle_hits` have no hit. A cut lies within 1 mm below `clear_m` at back-off 0. |
| Tags | The exact degradation list. Not a refusal prefix. `degradation_cause` is None. `reverse_dispatch` returns executed for a shortened reverse and refused for a refused one. `cluster_options.executed_key` gives `("reverse", ...)`. |
| Plans | The default plan keeps the reverse legs and matches dispatch. A verbatim reverse plan stays `vlm_verbatim` and matches dispatch. An unrepairable reverse is still flagged and matches dispatch. |
| Params | Dump omits all three keys when off and carries them when on. Minimum must be > 0. Back-off must be ≥ 0. The fragment merged over `s1b_dynamic_shield_escort.yaml` loads and differs from the base only in the guard keys. |

Plus `tests/unit/test_m5_node_grounding.py::test_startup_logs_reverse_shortening_when_on`.

Runs: one file per pytest process, main checkout venv, worktree `vgu-vlm-swarm-v7u`. All passed:

| File | Result |
|---|---|
| `test_reverse_guard_shortening.py` | 31 passed |
| `test_reverse_obstacle_guard.py` | 29 passed (unchanged) |
| `test_m5_node_grounding.py` | 23 passed |
| `test_command_grounder_derived.py` | 68 passed |
| `test_plan_dispatch_mismatch.py` | 26 passed |
| `test_escort_obstacle_guard.py` | 35 passed |

The full unit suite was not run (memory constraint on the host).

---

## 6. Offline Replay

`scripts/reverse_obstacle_replay.py` now adds a third re-grounding: guard plus shortening at the default minimum and back-off. Its output looks like `| shorten: shortened <robot>:<obstacle>:<from>-><to>; ...` or `| shorten: still refused`.

- **Input:** every bundle with `orchestrator.overlaid.yaml` under the evidence directory `vgu-vlm-swarm-evidence-2026-11-16` (read-only, outside the repo), 277 bundles.
- **Output:** 52 rows. "Off" reproduces live in every row.

### 6.1 Results

**Refused commands under the guard alone: 17.** These are the 14 refusals of the predecessor report (13 October S1b commands and m5V `95066420`), plus the scripted safety test sfT `1a205fbd`, and two v4 per-cluster commands (`v4pcs_pos27` `5d51cf8d`, `v4pcs_pos26` `98ff87f6`).

| | Commands | Blocked legs |
|---|---|---|
| Shortened (min 0.5, back-off 0.1) | 10 | 12 |
| Still refused | 7 | 12 |

**Still refused (7):**

| Command | Blocking leg(s), `clear_m` | Recorded outcome |
|---|---|---|
| `95066420` | r4 0.305 | sub-margin graze |
| `652ac9ac` | 0.337 | sub-margin graze |
| `d5541ff0` | 0.487 | contact |
| `c7aeaac1` | r1 0.363 | contact by r4 |
| `ea23b1a7` | 0.539 − 0.1 < 0.5 | contact |
| `9cf93ebe` | r2 0.584 − 0.1 < 0.5 | contact |
| sfT `1a205fbd` | 0.323 | scripted block |

**Shortened (10):**

| Command | Cut | Recorded outcome |
|---|---|---|
| `d374802a` r2 | 1.3 → 1.167 | contact during the 1.260 m run |
| `ede6d209` r3 | → 1.057 | untested |
| `8bf906be` r5 | → 0.742 | contact after 1.188 m |
| `09647748` r3 | → 1.101 | untested |
| `93100ae3` r3 | → 0.626 | pinned at 0.743 m |
| `a3bbc017` r3 | → 0.591 | contact after 0.978 m |
| `f06c33b3` r2, r4 | → 1.036, 1.135 | untested and robot-level false positive |
| `c417cbff` r1 | → 0.641 | the one command-level false positive |
| v4pcs `5d51cf8d` r1, r4 | → 1.046, 0.899 | not in §8.5 |
| v4pcs `98ff87f6` r3 | → 0.680 | not in §8.5 |

Recorded outcomes are from the predecessor report's §8.5; section 6.3 measures the cut portion directly.

- **The 14 refusals of §8.5:** 8 shortened and 6 still refused (October only: 8 and 5). With back-off 0 it would be 10 and 4: arithmetic on the recorded `clear_m` values, consistent with the script.
- **Where cuts end:** every cut that has a recorded contact distance ends before it by at least 0.117 m (`93100ae3`). For `d374802a` the GT minimum gap's position along the run was not extracted.

### 6.2 Counting Basis

- **Per involved robot (the brief's "29 legs"):** the replay has 29 `s1b_*` rows with a refused verdict, one per involved robot of the 13 October refused commands; every one became an 8 s wait. With shortening on, 16 of them would run (9 cut, 7 unmodified because their own leg was clear) and 13 would still wait.
- **Per blocked leg (the predecessor report's basis):** 20 blocked legs over its 14 refusals, 6 robot-level false positives.
- The brief's "15 false positives" could not be reproduced from either basis.

### 6.3 Ground Truth Over the Cut Portion

The criterion was fixed before the gaps were printed. A cut leg **passes** when the minimum URDF-footprint gap to every authored box, over the recorded run up to the cut distance, is at least 0.05 m (the declared margin). It **fails** below that. It is **untested** when the live run stopped short of the cut.

Method: `_physical` from the replay script, given the cut distance instead of the live one. `--contact-root` is this worktree (`isaac/vgu_sim/contact_geometry.py`, model `urdf_footprint_v1`). Ad hoc runner, not committed.

| Leg | Cut (m) | Moved to (m) | Min gap (m) | Verdict |
|---|---|---|---|---|
| `c417cbff` r1 | 0.641 | 0.645 | 0.0773 | pass |
| `8bf906be` r5 | 0.742 | 0.740 | 0.0803 | pass |
| `93100ae3` r3 | 0.626 | 0.625 | 0.0922 | pass |
| `a3bbc017` r3 | 0.591 | 0.588 | 0.0693 | pass |
| `f06c33b3` r2 | 1.036 | 1.033 | 0.0616 | pass |
| v4pcs `5d51cf8d` r1 | 1.046 | 1.044 | 0.1035 | pass |
| v4pcs `5d51cf8d` r4 | 0.899 | 0.900 | 0.1229 | pass |
| `d374802a` r2 | 1.167 | 1.164 | **0.0147** | **fail** (under the margin, above the 0.005 m contact threshold) |
| `ede6d209` r3 | 1.057 | 0.618 | 0.2427 | untested |
| `09647748` r3 | 1.101 | 0.065 | 0.3997 | untested |
| `f06c33b3` r4 | 1.135 | 0.497 | 0.3471 | untested |
| v4pcs `98ff87f6` r3 | 0.680 | 0.586 | 0.1027 | untested |

Result: 7 pass, 1 fail, 4 untested out of 12 cut legs. The default was **not** retuned after seeing this. `d374802a` r2 alone would need a larger back-off; the owner should set the value with this table in view.

---

## 7. Limits

- **Not validated live.** No VM run. Section 6.3 checks only the first `cut` metres of the recorded 1.3 m runs, not a dispatched cut leg (no end-of-leg deceleration, same start drift).
- **Both values are implementer's choices pending owner confirmation:** `reverse_min_useful_m` 0.5 and `reverse_shorten_backoff_m` 0.1. The back-off rests on four GT legs, and section 6.3 shows one cut leg (`d374802a` r2) still below the margin at 0.1 m.
- **Physical stopping is not modelled.** The cut assumes M4's odometry-closed backup stops at the dispatched distance from the snapshot pose. M4 overshoot, the snapshot-to-handover drift and the chassis rear extent are covered only by the back-off.
- **Inherited from the guard:** square-cornered growth, declared walls over open arms, undeclared barriers unseen, and `junction_clear` recede legs not covered.
- **Does a shortened reverse still resolve the deadlock?** Shorter backups open less room. This was not evaluated; the minimum is a usefulness floor, not a resolution guarantee.

---

## 8. Files

- `reasoning/rag/maneuver_geometry.py`: three keys and dump omission.
- `reasoning/rag/command_grounder.py`: `_reverse_obstacle_verdict`, `_shorten_reverse_legs`, `REVERSE_SHORTENED_TAG`, the dispatch branch, and the `DEGRADATION_TAGS` entry.
- `ros2_ws/src/swarm_orchestrator/swarm_orchestrator/orchestrator_node.py`: startup-line suffix.
- `config/grounding/reverse_obstacle_shorten.fragment.yaml`
- `scripts/reverse_obstacle_replay.py`: shorten verdict.
- `tests/unit/test_reverse_guard_shortening.py`, `tests/unit/test_m5_node_grounding.py`
