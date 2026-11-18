"""Reverse shortening and the yield back-out guard, all keys on together.

Both mechanisms are default-off and were only tested alone
(`test_reverse_guard_shortening.py`, `test_yield_backout_obstacle_guard.py`).
Each test here compares the all-keys output with the single-mechanism output
on that mechanism's own fixture scene, so it pins independence rather than
restating values.
"""

from __future__ import annotations

from typing import Any

from reasoning.rag.maneuver_geometry import GroundingParams
from tests.unit import test_reverse_obstacle_guard as rev
from tests.unit import test_yield_backout_obstacle_guard as yld
from tests.unit.test_m5_node_grounding import _node
from tests.unit.test_m5_node_probe import node_env  # noqa: F401  (fixture)

_REVERSE_KEYS: dict[str, Any] = {"reverse_obstacle_guard": True, "reverse_obstacle_shorten": True}
_YIELD_KEYS: dict[str, Any] = {"yield_backout_obstacle_guard": True}
_ALL_KEYS: dict[str, Any] = {**_REVERSE_KEYS, **_YIELD_KEYS}


def test_blocked_reverse_is_shortened_as_with_reverse_keys_only():
    case = rev.CASES[rev.ONE_BLOCKED]
    reverse_only = rev._ground(case, rev._params(case, **_REVERSE_KEYS))
    assert any("reverse" == a["action"] for a in reverse_only["actions"])
    assert rev._ground(case, rev._params(case, **_ALL_KEYS)) == reverse_only


def test_blocked_derived_yield_is_refused_as_with_yield_key_only():
    yield_only = yld._ground(yld._params(**_YIELD_KEYS))
    assert yld.TAG in yield_only["degradations"]
    assert yld._ground(yld._params(**_ALL_KEYS)) == yield_only


def test_clear_reverse_dispatches_unchanged_with_all_keys():
    case = rev.CASES[rev.CLEAR]
    reverse_only = rev._ground(case, rev._params(case, **_REVERSE_KEYS))
    assert rev._ground(case, rev._params(case, **_ALL_KEYS)) == reverse_only
    assert reverse_only == rev._ground(case, rev._params(case))


def test_clear_yield_dispatches_unchanged_with_all_keys():
    obstacles = (yld.OFF_LINE,)
    yield_only = yld._ground(yld._params(**_YIELD_KEYS), obstacles)
    assert yld._ground(yld._params(**_ALL_KEYS), obstacles) == yield_only
    assert yield_only == yld._ground(yld._params(), obstacles)


def test_params_dump_carries_both_mechanisms():
    reverse_only = GroundingParams(**_REVERSE_KEYS).model_dump(mode="json")
    yield_only = GroundingParams(**_YIELD_KEYS).model_dump(mode="json")
    combined = GroundingParams(**_ALL_KEYS).model_dump(mode="json")
    assert combined == {**reverse_only, **yield_only}


def _startup_tail(node_env, tmp_path, name: str, keys: dict[str, Any]) -> str:  # noqa: F811
    path = tmp_path / f"{name}.yaml"
    body = "".join(f"  {key}: {str(value).lower()}\n" for key, value in keys.items())
    path.write_text(f"grounding:\n  mode: derived\n{body}", encoding="utf-8")
    node = _node(node_env, tmp_path, grounding_params_path=str(path),
                 stage2_retreat_selection=False)
    [line] = node.get_logger().matching("grounding mode=")
    return line.split("stage2_retreat_selection=False", 1)[1]


def test_startup_line_carries_both_mechanisms(node_env, tmp_path):  # noqa: F811
    reverse_tail = _startup_tail(node_env, tmp_path, "reverse", _REVERSE_KEYS)
    yield_tail = _startup_tail(node_env, tmp_path, "yield", _YIELD_KEYS)
    combined_tail = _startup_tail(node_env, tmp_path, "all", _ALL_KEYS)
    assert reverse_tail and yield_tail
    assert combined_tail == reverse_tail + yield_tail
