# Replay Discrepancy Notes

**Prepared:** 2026-11-19

**Revision history:**

- Initial draft: why 22 rows of the yield back-out replay do not reproduce, and where the reverse guard's "15 false positives" come from.

---

## Summary

- **A.** All 22 non-reproducing rows are one class: grounder code changed after the run (prereg-v3 A25, `1baa198`, 2026-10-12 01:29 +0700). Today's grounder adds `backup_facing_rad` and `backup_reference_yaw_rad` to a derived yield on a dynamic view. The 22 live yields predate A25 and carry neither key. Every other yield parameter, and the full action list and degradations apart from those two keys, match. Counts: input difference 0, code change 22, other live path 0, parsing bug 0.
- **The "key changed none" result does not hold for the 22.** The guard sweeps along `backup_facing_rad` when it is set. Live October M4 backed along heading + pi. Swept along the live heading, 10 of the 22 legs hit a declared box (see A.3). For the 26 rows that reproduce, the yield leg is the live one and the result stands.
- **B.** The 15 is a leg count from the reconciliation report's section 7.2 (pilots, reverse guard: L 29, F 15). F means refused leg that M4 COMPLETED with a box gap of at least 0.05 m. It counts 6 blocked legs plus 9 co-refused legs whose own path was clear. Tonight's per-blocked-leg basis finds only the 6.

---

## A. Yield Back-Out Replay: 22 Rows

### A.1 Verified by Running

The script `scripts/yield_backout_obstacle_replay.py` ran on the v7x tree over all 279 bundles. It gave 48 rows, 22 of them `DIFFERS`, the same set the author reported.

A scratch diff (not committed) printed live against replayed yield parameters for each of the 22 rows. The only differing keys in every row are `backup_facing_rad` and `backup_reference_yaw_rad`: absent live, present in the replay. Example: `s1b_E3` `39022242`, live none, replay facing −3.141593 and reference yaw 2.68882. Backup distance and every other yield parameter are equal. Degradations are equal in all 22 rows. The non-yield actions are equal too.

The split is clean by date. All 22 rows come from bundles stamped 2026-10-08 to 2026-10-11 17:23, which is `s1r_E1`, `s1a_A1`–`A3r` and `s1b_E3`–`E17`. Every reproduced dynamic-view row comes from 2026-10-11 19:07 (`s1b_E18`) or later, and its live yield carries `backup_facing_rad`. If the VM stamps are UTC (inferred), the A25 commit at 18:29 UTC falls between `E17` and `E18`.

### A.2 Read in Code

- `git log -S backup_facing_rad -- reasoning/`: the key was introduced by `1baa198` "fix: dynamic yield backs along the swept axis (A25)". That commit adds the two keys in `_ground_derived` when `params.dynamic_scene_arms` is on, and it changes M4 (`nav2_adapter.py`, `command_bus_node.py`) so M4 holds that line.
- All 22 rows run with `dynamic_scene_arms` on.
- Candidate causes (1), (3) and (4) are excluded. With the parameters equal apart from the two A25 keys, no missing input changes the yield action:
  - The replay's `retreat_choice` and `goal_references` inputs do not affect it.
  - It is the `ground_reasoner_result` output.
  - The parsing is correct.

### A.3 Consequence for the Guard Verdict

`_yield_backout_obstacle_hit` (`reasoning/rag/command_grounder.py`) sweeps along `backup_line_facing` on a dynamic view, else along heading + pi. In the 22 rows the replay therefore checks the post-A25 leg, not the leg October M4 drove.

The scratch run swept the live heading + pi, the live `backup_distance_m` and the guard's margin (`escort_obstacle_margin_m` on the declared geometry, an approximation of the resolved view). It found 10 of the 22 legs hitting a declared box:

- `s1b_E3` (×7; only `6357a36f` and `db780980` are clear): obstacle_1 or obstacle_2, clear 0.557–0.878 m;
- `E11` `7a47f2f7`: obstacle_1 at 0.598 m;
- `E14` `c5a5e687`: obstacle_2 at 0.266 m;
- `E17` `6745a136`: obstacle_1 at 1.059 m.

None of these was checked against ground truth. They are leads, not refusals. Two of them, `7a47f2f7` and `6745a136`, are the yield backups on which the stall abort fires (reconciliation report 7.1).

### A.4 Reproduced Rows, and Why the Reverse Replay Reproduces Everything

- **Reproduced rows.** 26 rows reproduce: 13 match the full command and 13 match only the yield action. In those 13 the retreat-shield holds on bystanders differ, `grounding=retreat_shield:*` live and missing or moved in the replay. The script does not pass `task_intents`, which `apply_retreat_shield` reads; the cause is read in code and was not isolated. The script compares only the yield action, so this does not touch its verdict.
- **Reverse replay.** `scripts/reverse_obstacle_replay.py` ran too: 52 rows, all reproduced, including pre-A25 October bundles (`E6`–`E17`). Its comparison is stricter, covering all actions and degradations. It still reproduces because:
  - A25 changes only yield parameters.
  - The retreat shield acts only on commands carrying a derived yield.
  - `reverse` does not read `retreat_choice` or task intents.

---

## B. The Reverse Guard's "15 False Positives"

### B.1 Source

The figure comes from `docs/reports/2026-11-15-failure-cause-reconciliation.md` (main), section 7.2, row "Pilots: reverse guard": L 29, J 9 (8 + 1), F 15, UT 5. Its blocked split is 8 / 1 / 3 / 6, with 11 co-refused clear legs.

Definitions are in section 7.1:

- The unit is the dispatched leg, one per involved robot.
- A guard refuses a whole command, so every leg of a refused command counts.
- A false positive is a leg "driven to completion with gap ≥ 0.05 m" to declared boxes.

### B.2 Recount (Verified by Running)

The recount used `07_failure_cause_evidence/.../reconciliation/interception_by_leg.tsv`. It has 29 pilot legs with `reverse_guard_refuses=True`, in 13 commands:

| Leg role | Outcome | Legs |
|---|---|---|
| Blocked | contact or pinned | 8 |
| Blocked | sub-margin graze | 1 |
| Blocked | untested | 3 |
| Blocked | false positive | 6 |
| Co-refused clear | COMPLETED, gap 0.083–0.385 m | 9 |
| Co-refused clear | FAILED, no contact (untested) | 2 |

Arithmetic:

- F = 6 + 9 = 15;
- UT = 3 + 2 = 5;
- J = 8 + 1 = 9;
- L = 18 blocked + 11 co-refused = 29.

### B.3 Consistency With Tonight's Replay

The 29 is the same unit as tonight's "29 `s1b_*` rows, one per involved robot of the 13 October refused commands", so the two agree.

Tonight's report tested false positives only on blocked legs, which gives 6. It did not class the co-refused legs by their own outcome, so the 9 were not counted.

Tonight's 17 commands, 10 shortened and 7 still refused, and its 12 cut legs span every stratum (m5V, sfT, v4pcs) and count blocked legs. They are a different scope and are not comparable to the 15.

Note that 9 of the 15 are legs refused only because the command was refused. At command level the guard report has 1 false positive (`c417cbff`).

---

## Not Done

- No ground-truth check of the 10 heading-line hits in A.3.
- No runtime commit pin was found in the bundles (`CONDITION.txt`, `build.log`, `restore_build.log`, `launcher.log`, `driver.log` of `E17` and `E18`). Attributing the rows to A25 rests on the A25 keys being present or absent and on the date split.
- The cause of the retreat-shield difference in the 13 rows was not isolated.
- No code was changed. The scratch diagnostics are not committed.
