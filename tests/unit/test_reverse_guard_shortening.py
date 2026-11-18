"""Reverse guard shortening: cut a blocked backup leg instead of refusing the reverse.

Under `GroundingParams.reverse_obstacle_shorten` (read only with
`reverse_obstacle_guard` on), each blocked leg is cut to its
`ReverseObstacleHit.clear_m` less `reverse_shorten_backoff_m`, floored to the
millimetre, when that reaches `reverse_min_useful_m`, and the cut legs are
re-swept; one leg short of the
minimum keeps today's strict refusal for the whole reverse. Report:
docs/reports/2026-11-19-reverse-guard-shortening.md.

Fixture cases (`tests/unit/test_reverse_obstacle_guard.py`): `e12_d374802a`
(robot_2 clears 1.267 m of its 1.3 m leg, robot_4 clear), `m5v_95066420`
(robot_4 clears 0.305 m, robot_5 0.844 m), `m5v_b07a700f` (all clear).
"""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from swarm_orchestrator.reasoning_pipeline import load_grounding_source

from reasoning.rag.cluster_options import executed_key
from reasoning.rag.command_grounder import (
    degradation_cause,
    plan_matches_dispatch,
)
from reasoning.rag.escort_obstacles import reverse_obstacle_hits
from reasoning.rag.maneuver_geometry import GroundingParams
from reasoning.rag.plan_dispatch_mismatch import reverse_dispatch
from tests.unit.test_reverse_obstacle_guard import (
    BLOCKED,
    CASES,
    CLEAR,
    FRAGMENT,
    KIT_BASE,
    ONE_BLOCKED,
    REPO_ROOT,
    _decision,
    _frame,
    _ground,
    _ids,
    _obstacles,
    _params,
    _plan,
    _verify,
)

SHORTEN_FRAGMENT = REPO_ROOT / "config/grounding/reverse_obstacle_shorten.fragment.yaml"
_MARGIN = 0.14


def _guard(case: dict[str, Any], **updates: Any) -> GroundingParams:
    return _params(case, reverse_obstacle_guard=True, **updates)


def _shorten(case: dict[str, Any], **updates: Any) -> GroundingParams:
    return _guard(case, reverse_obstacle_shorten=True, **updates)


def _reverse_legs(command: dict[str, Any]) -> list[tuple[str, float]]:
    return [
        (a["robot_id"], a["parameters"]["backup_distance_m"])
        for a in command["actions"]
        if a["action"] == "reverse"
    ]


# ---- key off: byte-identical ----


@pytest.mark.parametrize("name", sorted(CASES))
def test_command_is_identical_to_guard_only_when_shorten_off(name):
    case = CASES[name]
    off = _guard(case, reverse_obstacle_shorten=False, reverse_min_useful_m=0.1)
    assert _ground(case, off) == _ground(case, _guard(case))


@pytest.mark.parametrize("name", sorted(CASES))
def test_shorten_has_no_effect_when_guard_off(name):
    case = CASES[name]
    assert _ground(case, _params(case, reverse_obstacle_shorten=True)) == _ground(
        case, _params(case)
    )


def test_legacy_mode_ignores_shortening():
    case = CASES[ONE_BLOCKED]
    on = _shorten(case, mode="legacy")
    assert _ground(case, on) == _ground(case, _params(case, mode="legacy"))


# ---- the rule ----


def test_blocked_leg_is_cut_to_clear_length_less_backoff_when_room_reaches_minimum():
    case = CASES[ONE_BLOCKED]
    command = _ground(case, _shorten(case))
    assert _reverse_legs(command) == [("robot_2", 1.167), ("robot_4", 1.3)]


def test_blocked_leg_is_cut_to_its_clear_length_when_backoff_zero():
    case = CASES[ONE_BLOCKED]
    command = _ground(case, _shorten(case, reverse_shorten_backoff_m=0.0))
    assert _reverse_legs(command) == [("robot_2", 1.267), ("robot_4", 1.3)]


def test_reverse_is_refused_when_backoff_takes_a_leg_below_minimum():
    case = CASES[BLOCKED]
    # robot_4 clears 0.305 m: 0.305 >= 0.3, but 0.305 - 0.1 is not.
    command = _ground(case, _shorten(case, reverse_min_useful_m=0.3))
    assert command == _ground(case, _guard(case))


def test_reverse_is_refused_when_room_is_below_minimum():
    case = CASES[ONE_BLOCKED]
    # robot_2 clears 1.267 m, under a 1.3 m minimum: today's strict refusal.
    command = _ground(case, _shorten(case, reverse_min_useful_m=1.3))
    assert command == _ground(case, _guard(case))
    assert all(a["action"] == "temporary_wait" for a in command["actions"])


def test_one_unrepairable_leg_refuses_the_whole_reverse():
    case = CASES[BLOCKED]
    # robot_5 (0.844 m) could be cut, robot_4 (0.305 m) cannot: no partial
    # reverse, and the refusal is exactly the guard-only one.
    assert _ground(case, _shorten(case)) == _ground(case, _guard(case))


def test_every_blocked_leg_is_cut_when_all_reach_minimum():
    case = CASES[BLOCKED]
    params = _shorten(case, reverse_min_useful_m=0.3, reverse_shorten_backoff_m=0.0)
    assert _reverse_legs(_ground(case, params)) == [("robot_4", 0.305), ("robot_5", 0.843)]


def test_clear_reverse_is_unchanged_when_shorten_on():
    case = CASES[CLEAR]
    assert _ground(case, _shorten(case)) == _ground(case, _params(case))


@pytest.mark.parametrize(
    ("name", "minimum", "backoff"), [(ONE_BLOCKED, 0.5, 0.1), (BLOCKED, 0.3, 0.0)]
)
def test_shortened_legs_have_no_hit_on_resweep(name, minimum, backoff):
    case = CASES[name]
    params = _shorten(case, reverse_min_useful_m=minimum, reverse_shorten_backoff_m=backoff)
    command = _ground(case, params)
    assert reverse_obstacle_hits(_reverse_legs(command), _frame(case), _obstacles(), _MARGIN) == []


def test_shortened_leg_stays_within_one_millimetre_under_the_clear_length():
    case = CASES[BLOCKED]
    original = dict(_reverse_legs(case["dispatched_command"]))
    hits = {
        h.robot_id: h.clear_m
        for h in reverse_obstacle_hits(
            list(original.items()), _frame(case), _obstacles(), _MARGIN
        )
    }
    params = _shorten(case, reverse_min_useful_m=0.3, reverse_shorten_backoff_m=0.0)
    command = _ground(case, params)
    for robot_id, cut_m in _reverse_legs(command):
        assert hits[robot_id] - 0.001 < cut_m <= hits[robot_id]


# ---- tags and their consumers ----


def test_shortened_leg_carries_its_own_tag():
    case = CASES[ONE_BLOCKED]
    command = _ground(case, _shorten(case))
    assert command["degradations"] == [
        "reverse=shortened:robot_2:obstacle_5:1.3->1.167",
        "grounding=dynamic_arms:lane:x",
    ]


def test_shortened_tag_is_not_a_refusal_tag():
    case = CASES[ONE_BLOCKED]
    tags = _ground(case, _shorten(case))["degradations"]
    assert not any(t.startswith("reverse=infeasible") for t in tags)
    assert not any("reverse_hits_obstacle" in t for t in tags)


def test_shortened_tag_maps_to_no_measurement_cause():
    assert degradation_cause("reverse=shortened:robot_2:obstacle_5:1.3->1.267") is None


def test_shortened_reverse_is_logged_as_executed():
    case = CASES[ONE_BLOCKED]
    trace = reverse_dispatch("reverse", _ground(case, _shorten(case)))
    assert trace.status == "executed"
    assert trace.reversed_robot_ids == ("robot_2", "robot_4")


def test_refused_reverse_is_still_logged_as_refused_when_shorten_on():
    case = CASES[BLOCKED]
    assert reverse_dispatch("reverse", _ground(case, _shorten(case))).status == "refused"


def test_shortened_reverse_counts_as_executed_for_cluster_options():
    case = CASES[ONE_BLOCKED]
    assert executed_key("reverse", _ground(case, _shorten(case))) == (
        "reverse",
        "robot_2",
        "robot_4",
    )


# ---- dispatch, default plan and plan audit agree ----


def test_default_plan_keeps_reverse_legs_when_shortened():
    case = CASES[ONE_BLOCKED]
    params = _shorten(case)
    decision = _decision(case, proposed_plan=None)
    verified = _verify(case, params, decision)
    by_robot = {leg.robot_id: leg.action for leg in verified.legs}
    assert (by_robot["robot_2"], by_robot["robot_4"]) == ("reverse", "reverse")
    assert plan_matches_dispatch(verified.legs, _ground(case, params, decision), _ids(case))


def test_plan_audit_keeps_a_verbatim_reverse_plan_when_shortened():
    case = CASES[ONE_BLOCKED]
    params = _shorten(case)
    decision = _decision(
        case, proposed_plan=_plan(case, {"robot_2": "reverse", "robot_4": "reverse"})
    )
    verified = _verify(case, params, decision)
    assert verified.provenance == "vlm_verbatim"
    assert plan_matches_dispatch(verified.legs, _ground(case, params, decision), _ids(case))


def test_plan_audit_still_flags_an_unrepairable_reverse_when_shorten_on():
    case = CASES[BLOCKED]
    params = _shorten(case)
    decision = _decision(
        case, proposed_plan=_plan(case, {"robot_4": "reverse", "robot_5": "reverse"})
    )
    verified = _verify(case, params, decision)
    assert verified.provenance != "vlm_verbatim"
    assert plan_matches_dispatch(verified.legs, _ground(case, params, decision), _ids(case))


# ---- params ----


def test_params_dump_omits_shortening_keys_when_off():
    dump = GroundingParams(reverse_obstacle_guard=True).model_dump(mode="json")
    assert "reverse_obstacle_shorten" not in dump
    assert "reverse_min_useful_m" not in dump
    assert "reverse_shorten_backoff_m" not in dump


def test_params_dump_carries_shortening_keys_when_on():
    dump = GroundingParams(reverse_obstacle_shorten=True).model_dump(mode="json")
    assert dump["reverse_obstacle_shorten"] is True
    assert dump["reverse_min_useful_m"] == 0.5
    assert dump["reverse_shorten_backoff_m"] == 0.1


def test_backoff_must_not_be_negative():
    with pytest.raises(ValidationError):
        GroundingParams(reverse_shorten_backoff_m=-0.01)


def test_min_useful_distance_must_be_positive():
    with pytest.raises(ValidationError):
        GroundingParams(reverse_min_useful_m=0.0)


def test_fragments_turn_on_guard_and_shortening_over_the_kit_grounding_file(tmp_path):
    base = yaml.safe_load(KIT_BASE.read_text(encoding="utf-8"))
    guard = yaml.safe_load(FRAGMENT.read_text(encoding="utf-8"))
    shorten = yaml.safe_load(SHORTEN_FRAGMENT.read_text(encoding="utf-8"))
    assert shorten == {
        "grounding": {
            "reverse_obstacle_shorten": True,
            "reverse_min_useful_m": 0.5,
            "reverse_shorten_backoff_m": 0.1,
        }
    }
    merged = {
        **base,
        "grounding": {**base["grounding"], **guard["grounding"], **shorten["grounding"]},
    }
    path = tmp_path / "grounding.yaml"
    path.write_text(yaml.safe_dump(merged), encoding="utf-8")
    on = load_grounding_source(path).params
    off = load_grounding_source(KIT_BASE).params
    assert on.reverse_obstacle_shorten is True
    assert on.reverse_min_useful_m == 0.5
    assert on.reverse_shorten_backoff_m == 0.1
    assert (
        on.model_copy(
            update={"reverse_obstacle_guard": False, "reverse_obstacle_shorten": False}
        )
        == off
    )
