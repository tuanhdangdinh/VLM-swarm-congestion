"""Yield back-out obstacle guard: the yielder's straight backup must clear the declared boxes.

The escort and reverse guards (docs/reports/2026-11-15-escort-obstacle-guard.md,
section 8.2) left the derived yield's back-out leg unswept on a declared
(non-dynamic) geometry: the retreat candidates are swept against static boxes
only under a dynamic-arms view. Under `GroundingParams.yield_backout_obstacle_guard`
the yielder's leg (snapshot start, heading theta + pi, the dispatched
`backup_distance_m`) is swept with the reverse guard's own test against boxes
grown by `robot.half_width_m + retreat_box_margin_m`; a blocked leg refuses
the yield into the feasibility gate's wait fan-out.

Scene: the two-robot head-on of `test_command_grounder_derived.py`. robot_1
yields from (-0.3, 0.0) facing +x, so it backs up along -x for 1.489 m.
A 0.1 m box at (-0.7, 0.0) sits on that line (grown by the 0.09 m half-width, its
face is 0.260 m behind robot_1); one at (-0.7, 1.5) does not.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

from swarm_orchestrator.reasoning_pipeline import load_grounding_source, yield_refusal_fan_out

from reasoning.rag.command_grounder import (
    degradation_cause,
    ground_reasoner_result,
    plan_matches_dispatch,
    verify_and_repair_plan,
)
from reasoning.rag.maneuver_geometry import GroundingParams
from reasoning.rag.scene_geometry import CorridorGeometry, SceneGeometry
from reasoning.vlm.models import (
    CongestionDecision,
    ProposedPlanLeg,
    ReasonerDiagnostics,
    ReasonerResult,
    RobotStateInput,
    SnapshotFrame,
    StaticObstacleInput,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FRAGMENT = REPO_ROOT / "config/grounding/yield_backout_obstacle_guard.fragment.yaml"
KIT_BASE = REPO_ROOT / "config/grounding/s1b_dynamic_shield_escort.yaml"
IDS = ["robot_1", "robot_2"]
ON_LINE = StaticObstacleInput(obstacle_id="obstacle_9", x=-0.7, y=0.0, size_x_m=0.1, size_y_m=0.1)
OFF_LINE = StaticObstacleInput(obstacle_id="obstacle_9", x=-0.7, y=1.5, size_x_m=0.1, size_y_m=0.1)
TAG = "yield=infeasible:backout_hits_obstacle:robot_1:obstacle_9:0.260"
# sha256 of the key-off outputs computed on `main` (0f1111d), before the key
# existed: the command for every obstacle set, and the plan verifier's output
# for a yield plan and for no plan.
MAIN_COMMAND_SHA256 = "9ba9dff952292403a904ff53deeaae8898dea70fecafacbbad48b7c45a882818"
MAIN_VERIFY_PLAN_SHA256 = "63c2f70b6f44c96b5edf2f862b21e9329db49ab8a387b65d6a7dae7a841abd53"
MAIN_VERIFY_DEFAULT_SHA256 = "0ec2645aad926146bf07da78d0577cfeaf290c6c1842abe25e258b1211247574"


def _decision(**updates: Any) -> CongestionDecision:
    base: dict[str, Any] = {
        "congestion_detected": True,
        "type": "deadlock",
        "involved_robots": IDS,
        "root_cause": "head-on standoff",
        "strategy": "yield",
        "justification": "j",
        "yield_robot": "robot_1",
    }
    return CongestionDecision(**{**base, **updates})


def _result(decision: CongestionDecision) -> ReasonerResult:
    diag = ReasonerDiagnostics(request_id="r", backend_id="mock", attempts=1, parse_status="valid")
    return ReasonerResult(request_id="r", decision=decision, raw_text="{}", diagnostics=diag)


def _frame() -> SnapshotFrame:
    return SnapshotFrame(
        stamp=1.0,
        robots=[
            RobotStateInput(robot_id="robot_1", x=-0.3, y=0.0, theta=0.0),
            RobotStateInput(robot_id="robot_2", x=0.3, y=0.0, theta=math.pi),
        ],
    )


def _geometry() -> SceneGeometry:
    return SceneGeometry(
        corridor=CorridorGeometry(
            axis="x", center_m=0.0, half_length_m=1.0, aisle_half_width_m=0.6, occluder_height_m=0.9
        )
    )


def _params(**updates: Any) -> GroundingParams:
    return GroundingParams(mode="derived", aisle_y_band_m=(-0.6, 0.6), **updates)


def _ground(
    params: GroundingParams,
    obstacles: tuple[StaticObstacleInput, ...] = (ON_LINE,),
    decision: CongestionDecision | None = None,
) -> dict[str, Any]:
    frame = _frame()
    return ground_reasoner_result(
        _result(decision or _decision()),
        robot_positions={s.robot_id: (s.x, s.y) for s in frame.robots},
        geometry=_geometry(),
        static_obstacles=obstacles,
        yield_feasibility_mode="off",
        snapshot=frame,
        params=params,
    )


def _verify(params: GroundingParams, decision: CongestionDecision):
    return verify_and_repair_plan(
        decision,
        _frame(),
        geometry=_geometry(),
        static_obstacles=(ON_LINE,),
        yield_feasibility_mode="off",
        grounding_params=params,
    )


def _plan_decision() -> CongestionDecision:
    return _decision(
        proposed_plan=[
            ProposedPlanLeg(robot_id="robot_1", action="yield"),
            ProposedPlanLeg(robot_id="robot_2", action="cross"),
        ]
    )


def _sha256(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def test_guard_off_command_matches_main_for_every_obstacle_set():
    for params in (_params(), _params(yield_backout_obstacle_guard=False)):
        for obstacles in ((ON_LINE,), (OFF_LINE,), ()):
            assert _sha256(_ground(params, obstacles)) == MAIN_COMMAND_SHA256


def test_guard_off_plan_verifier_matches_main():
    params = _params(yield_backout_obstacle_guard=False)
    plan = _verify(params, _plan_decision()).model_dump(mode="json")
    default = _verify(params, _decision()).model_dump(mode="json")
    assert (_sha256(plan), _sha256(default)) == (
        MAIN_VERIFY_PLAN_SHA256,
        MAIN_VERIFY_DEFAULT_SHA256,
    )


def test_guard_false_grounds_the_same_command_as_guard_absent():
    assert _ground(_params(yield_backout_obstacle_guard=False)) == _ground(_params())


def test_guard_off_dispatches_the_blocked_yield():
    command = _ground(_params())
    assert [a["action"] for a in command["actions"]] == ["yield", "temporary_wait"]


def test_clear_leg_dispatches_unchanged_when_guard_on():
    on = _ground(_params(yield_backout_obstacle_guard=True), (OFF_LINE,))
    assert on == _ground(_params(), (OFF_LINE,))


def test_guard_without_obstacles_dispatches_unchanged():
    assert _ground(_params(yield_backout_obstacle_guard=True), ()) == _ground(_params(), ())


def test_blocked_leg_refuses_the_yield_when_guard_on():
    command = _ground(_params(yield_backout_obstacle_guard=True))
    assert [a["action"] for a in command["actions"]] == ["temporary_wait", "temporary_wait"]
    assert [a["robot_id"] for a in command["actions"]] == IDS


def test_blocked_leg_carries_the_backout_tag_when_guard_on():
    command = _ground(_params(yield_backout_obstacle_guard=True))
    assert TAG in command["degradations"]


def test_backout_tag_cause_is_infeasible_geometry():
    assert degradation_cause(TAG) == "infeasible_geometry"


def test_blocked_leg_refusal_is_withheld_by_m5():
    command = _ground(_params(yield_backout_obstacle_guard=True))
    reason = yield_refusal_fan_out(command)
    assert reason is not None
    assert "robot_1's back-out enters obstacle_9 after 0.260 m" in reason


def test_reverse_key_leaves_the_blocked_yield_dispatched():
    assert _ground(_params(reverse_obstacle_guard=True)) == _ground(_params())


def test_escort_key_alone_never_emits_the_backout_tag():
    # robot_2's escort runs along the same line, so the escort guard reroutes
    # this yield on its own cause; the back-out tag needs its own key.
    command = _ground(_params(escort_obstacle_guard=True))
    assert not any("backout_hits_obstacle" in tag for tag in command["degradations"])


def test_yield_key_leaves_a_blocked_reverse_unchanged():
    reverse = _decision(strategy="reverse", yield_robot=None)
    on = _ground(_params(yield_backout_obstacle_guard=True), decision=reverse)
    assert on == _ground(_params(), decision=reverse)


def test_plan_verifier_flags_a_blocked_yield_leg_when_guard_on():
    params = _params(yield_backout_obstacle_guard=True)
    decision = _plan_decision()
    verified = _verify(params, decision)
    assert verified.provenance != "vlm_verbatim"
    assert plan_matches_dispatch(verified.legs, _ground(params, decision=decision), IDS)


def test_plan_verifier_keeps_the_yield_plan_when_guard_off():
    decision = _plan_decision()
    verified = _verify(_params(), decision)
    assert verified.provenance == "vlm_verbatim"
    assert plan_matches_dispatch(verified.legs, _ground(_params(), decision=decision), IDS)


def _aliased_decision() -> CongestionDecision:
    return _decision(
        strategy="priority_override",
        yield_robot=None,
        proposed_plan=[
            ProposedPlanLeg(robot_id="robot_1", action="yield"),
            ProposedPlanLeg(robot_id="robot_2", action="cross"),
        ],
    )


def _ground_aliased(params: GroundingParams) -> dict[str, Any]:
    frame = _frame()
    return ground_reasoner_result(
        _result(_aliased_decision()),
        robot_positions={s.robot_id: (s.x, s.y) for s in frame.robots},
        geometry=_geometry(),
        static_obstacles=(ON_LINE,),
        yield_feasibility_mode="off",
        snapshot=frame,
        params=params,
        priorities={"robot_2": 5},
    )


def test_aliased_yield_dispatch_refuses_with_waits_and_tag_when_guard_on():
    command = _ground_aliased(_params(yield_backout_obstacle_guard=True))
    assert [a["action"] for a in command["actions"]] == ["temporary_wait", "temporary_wait"]
    assert TAG in command["degradations"]


def test_plan_audit_agrees_with_dispatch_for_aliased_yield_when_guard_on():
    params = _params(yield_backout_obstacle_guard=True)
    verified = verify_and_repair_plan(
        _aliased_decision(),
        _frame(),
        geometry=_geometry(),
        static_obstacles=(ON_LINE,),
        yield_feasibility_mode="off",
        grounding_params=params,
        priorities={"robot_2": 5},
    )
    assert plan_matches_dispatch(verified.legs, _ground_aliased(params), IDS)


def test_plan_audit_refuses_aliased_yield_for_the_backout_hit_when_guard_on():
    params = _params(yield_backout_obstacle_guard=True)
    verified = verify_and_repair_plan(
        _aliased_decision(),
        _frame(),
        geometry=_geometry(),
        static_obstacles=(ON_LINE,),
        yield_feasibility_mode="off",
        grounding_params=params,
        priorities={"robot_2": 5},
    )
    assert verified.provenance != "vlm_verbatim"
    assert "backout_hits_obstacle" in (verified.rejection_reason or "") + " ".join(
        edit.reason for edit in verified.edits
    )


def test_non_aliased_yield_audit_ignores_priorities_when_guard_on():
    params = _params(yield_backout_obstacle_guard=True)
    without = _verify(params, _plan_decision())
    with_priorities = verify_and_repair_plan(
        _plan_decision(),
        _frame(),
        geometry=_geometry(),
        static_obstacles=(ON_LINE,),
        yield_feasibility_mode="off",
        grounding_params=params,
        priorities={"robot_2": 5},
    )
    assert with_priorities.model_dump(mode="json") == without.model_dump(mode="json")


def test_default_plan_waits_every_robot_when_guard_on():
    params = _params(yield_backout_obstacle_guard=True)
    verified = _verify(params, _decision())
    assert {leg.robot_id: leg.action for leg in verified.legs} == dict.fromkeys(IDS, "wait")


def test_params_dump_omits_the_guard_when_off():
    assert "yield_backout_obstacle_guard" not in GroundingParams().model_dump(mode="json")


def test_params_dump_carries_the_guard_when_on():
    dump = GroundingParams(yield_backout_obstacle_guard=True).model_dump(mode="json")
    assert dump["yield_backout_obstacle_guard"] is True


def test_fragment_turns_on_only_the_guard_over_the_kit_grounding_file(tmp_path):
    import yaml

    base = yaml.safe_load(KIT_BASE.read_text(encoding="utf-8"))
    fragment = yaml.safe_load(FRAGMENT.read_text(encoding="utf-8"))
    assert fragment == {"grounding": {"yield_backout_obstacle_guard": True}}
    merged = {**base, "grounding": {**base["grounding"], **fragment["grounding"]}}
    path = tmp_path / "grounding.yaml"
    path.write_text(yaml.safe_dump(merged), encoding="utf-8")
    on = load_grounding_source(path).params
    off = load_grounding_source(KIT_BASE).params
    assert on.yield_backout_obstacle_guard is True
    assert on.model_copy(update={"yield_backout_obstacle_guard": False}) == off
