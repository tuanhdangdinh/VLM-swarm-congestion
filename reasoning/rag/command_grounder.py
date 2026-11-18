import math
from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import combinations
from typing import Any, Literal, NamedTuple, get_args

from jsonschema import Draft202012Validator
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
)

from reasoning.rag.escort_clearance import (
    ESCORT_HITS_PARK_REASON,
    EscortLeg,
    escort_hits_park_reason,
    escort_park_violations,
    park_clearance_suffix,
)
from reasoning.rag.escort_obstacles import (
    BACKOUT_HITS_OBSTACLE_REASON,
    EscortObstacleHit,
    ReverseObstacleHit,
    backout_hits_obstacle_reason,
    backout_obstacle_hit,
    escort_hits_obstacle_reason,
    escort_obstacle_hits,
    escort_obstacle_margin_m,
    obstacle_hit_suffix,
    reverse_hits_obstacle_reason,
    reverse_obstacle_hits,
)
from reasoning.rag.grounding_view import (
    GroundingView,
    apply_backup_line_hold,
    apply_escort_headings,
    backup_follows_retreat,
    resolve_grounding_view,
)
from reasoning.rag.maneuver_geometry import (
    Derivation,
    GroundingParams,
    backup_line_facing,
    derive_backup_distance,
    derive_escort_distance,
    derive_queued_passer_clearance,
    lane_conflict_robot_ids,
    rank_recede_candidates,
    recede_axis_offset_m,
    recede_distance_m,
    recede_orders_equivalent,
    recede_pocket_offset_m,
    retreat_axes,
)
from reasoning.rag.retreat_candidates import (
    RetreatCandidate,
    generate_retreat_candidates,
    rank_candidates,
    reletter_candidates,
)
from reasoning.rag.retreat_shield import (
    RobotTaskIntent,
    apply_fresh_latch_fast_fail,
    apply_retreat_shield,
)
from reasoning.rag.scene_geometry import (
    SceneGeometry,
    along_m,
    arm_geometry,
    is_single_corridor,
    park_offset_m,
    passer_clearance_m,
    passer_travel_m,
    pull_off_lateral_m,
    release_pull_off_lateral_m,
    required_room_m,
    traverses_corridor,
    yield_feasible,
    yield_retreat_room_m,
)
from reasoning.schemas import load_schema
from reasoning.vlm.models import (
    CongestionDecision,
    PlanLegAction,
    ProposedPlanLeg,
    ReasonerResult,
    RetreatChoiceDecision,
    RobotStateInput,
    SnapshotFrame,
    StaticObstacleInput,
)
from reasoning.vlm.output_parser import DECISION_DEGRADATION_TAGS

# What to do when the yielder M2 named cannot physically reach its park point:
# "off" grounds the named yielder regardless (every artifact collected before
# this gate existed was produced this way), "swap" re-grounds the yield to a
# feasible involved robot, "refuse" only ever degrades to a temporary wait.
YieldFeasibilityMode = Literal["off", "swap", "refuse"]

# prereg-v3 R3.3 arm `dispatch-model-order-when-verified`: where a
# `junction_clear` resolution's RECEDE dispatch order comes from. "chi" (the
# inherited default) always dispatches `rank_recede_candidates`' order;
# "model_when_verified" dispatches the model's own `proposed_plan` recede
# order when that plan verified `vlm_verbatim`, and chi otherwise.
DispatchOrderSourceMode = Literal["chi", "model_when_verified"]
# Which order a decision's recede phases were actually dispatched in.
DispatchOrderSource = Literal["chi", "model"]


class CommandGroundingError(ValueError):
    """Raised when a grounded command is incomplete or invalid."""


# Fallback absolute map x the yielder parks at, used only when the caller
# supplies no `geometry`; with one, `park_offset_m` derives the offset from the
# declared scene instead. Hand-derived for head_on_deadlock: barrier blocks
# 0.90 m tall spanning x in [-1, 1] and an overhead camera at (0, 0, 3) put the
# blocks' projected top face on the marker plane (z = 0.21) at
# |x| ~= 1.0*(3-0.21)/(3-0.9) ~= 1.33; plus the 0.06 m marker half-width and a
# 0.3 m odometry margin that is ~1.69, rounded up to 1.8. 1.5 left only ~0.11 m
# of clearance and lost the marker in a live run (2026-09-16 run 7).
PARK_ABS_X_M = 1.8
# Bounds on the derived backup leg: under 0.3 m the reverse does not open the
# aisle at all, and 2.5 m is the longest run that stays inside the mapped aisle.
MIN_BACKUP_M = 0.3
MAX_BACKUP_M = 2.5
# Fallback margin added to the passer's distance-to-park so the hold only ends
# once the passer is clear of the parked yielder: 0.45 m safety radius (M4
# min_distance_m) plus a 0.20 m margin. Superseded by `passer_clearance_m` when
# the caller declares a geometry.
PASSER_CLEARANCE_M = 0.65
# Bounds on the derived escort leg. The upper bound must stay under what the
# 45 s hold backstop covers at the 0.1 m/s escort speed (4.5 m), otherwise the
# hold would expire mid-escort and both robots would re-enter the aisle.
MIN_ESCORT_M = 0.5
MAX_ESCORT_M = 4.0
# The legacy template's fixed backup distance (see `_ground_legacy`): every
# plain `reverse` leg, before the tracked-band clamp.
_FALLBACK_BACKUP_M = 1.3
# The legacy template's wait for a substituted or non-spatial strategy.
_LEGACY_WAIT_SEC = 8.0
# Degradation tag of a backup leg the reverse obstacle guard cut instead of
# refusing (`GroundingParams.reverse_obstacle_shorten`).
REVERSE_SHORTENED_TAG = "reverse=shortened"


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _passer_budget(escorts_m: Sequence[float]) -> float:
    # Backstop scale for a multi-passer yield, in units of one single-passer
    # hold: each passer costs max(1, escort / MAX_ESCORT_M), the ratio the
    # 45 s hold / 4.0 m escort pair was sized with. A backstop that expires
    # mid-crossing re-creates the 2026-07-03 re-deadlock.
    return sum(max(1.0, escort / MAX_ESCORT_M) for escort in escorts_m)


def resolve_robot_order(decision: CongestionDecision) -> list[str]:
    """Order the involved robots with the model's stated yielder listed first.

    Until this ordering existed, downstream grounding treated list position
    in `involved_robots` as the yielder channel; `yield_robot` makes that
    choice explicit instead.

    Scoped to `strategy == "yield"` only: `yield_robot` is only meaningful
    for that strategy, but other strategies also read position out of
    `involved_robots` for a different purpose (e.g. `reroute` sends
    `robot_ids[0]` to navigate and waits the rest). Reordering there on a
    stray or hallucinated `yield_robot` would silently swap which robot
    reroutes and which waits, so those strategies are left unchanged.

    Args:
        decision: Validated decision whose `yield_robot`, when set, is
            guaranteed by `CongestionDecision`'s validator to be a member of
            `involved_robots`.

    Returns:
        `involved_robots` unchanged unless `strategy == "yield"` and
        `yield_robot` is set and present, in which case `yield_robot` is
        moved to the front, with the remaining robots kept in their
        original relative order.
    """
    if (
        decision.strategy != "yield"
        or decision.yield_robot is None
        or decision.yield_robot not in decision.involved_robots
    ):
        return decision.involved_robots
    return [decision.yield_robot] + [
        robot_id for robot_id in decision.involved_robots if robot_id != decision.yield_robot
    ]


def validate_coordination_command(command: dict[str, Any]) -> dict[str, Any]:
    schema = load_schema("coordination_command")
    errors = sorted(Draft202012Validator(schema).iter_errors(command), key=str)
    if errors:
        messages = "; ".join(error.message for error in errors)
        raise CommandGroundingError(f"Command failed schema validation: {messages}")
    return command


def filter_command_robot_ids(
    command: dict[str, Any], allowed_robot_ids: set[str] | None
) -> dict[str, Any]:
    """Drop grounded actions for robots absent from the current scene snapshot.

    A yield's `crossing_order` (with its aligned `crossing_clear_m` /
    `crossing_escort_m` and, in dynamic mode, the escort headings) is pruned
    of the dropped robots too, and the remaining waits' `linked_position`
    renumbered to match: M4's ordered
    release would otherwise admit, and hold the yielder for, a robot that
    received no command. A command that drops nothing is returned unchanged.
    """
    if allowed_robot_ids is None:
        return command

    actions = [
        action
        for action in command.get("actions", [])
        if action.get("robot_id") in allowed_robot_ids
    ]
    if not actions:
        raise CommandGroundingError(
            "Command contains no actions for known robots: "
            f"allowed={sorted(allowed_robot_ids)}"
        )
    if len(actions) != len(command.get("actions", [])):
        actions = _prune_crossing_order(actions, allowed_robot_ids)
    return {**command, "actions": actions}


def _prune_crossing_order(
    actions: list[dict[str, Any]], allowed_robot_ids: set[str]
) -> list[dict[str, Any]]:
    pruned_order: list[str] | None = None
    result: list[dict[str, Any]] = []
    for action in actions:
        parameters = action.get("parameters") or {}
        order = parameters.get("crossing_order")
        if action.get("action") == "yield" and isinstance(order, list):
            keep = [i for i, robot_id in enumerate(order) if robot_id in allowed_robot_ids]
            pruned_order = [order[i] for i in keep]
            parameters = {**parameters, "crossing_order": pruned_order}
            for key in (
                "crossing_clear_m",
                "crossing_escort_m",
                "crossing_escort_heading_rad",
                "crossing_escort_reference_yaw_rad",
            ):
                values = parameters.get(key)
                if isinstance(values, list) and len(values) == len(order):
                    parameters[key] = [values[i] for i in keep]
            action = {**action, "parameters": parameters}
        result.append(action)
    if pruned_order is None:
        return result
    renumbered = []
    for action in result:
        parameters = action.get("parameters") or {}
        if "linked_position" in parameters and action.get("robot_id") in pruned_order:
            parameters = {
                **parameters,
                "linked_position": pruned_order.index(action["robot_id"]),
            }
            action = {**action, "parameters": parameters}
        renumbered.append(action)
    return renumbered


def _beyond_corridor_same_side(
    first: tuple[float, float],
    second: tuple[float, float],
    geometry: SceneGeometry,
) -> bool:
    """True when both robots sit past the corridor mouth on the same side.

    Backing either robot up from there re-enters or traverses the corridor
    instead of opening it (run C 2026-09-16 for yield; run 3 2026-09-17 for
    reverse, which drove a robot parked at its goal back into the aisle).
    """
    d_first = along_m(geometry, first) - geometry.corridor.center_m
    d_second = along_m(geometry, second) - geometry.corridor.center_m
    half_length = geometry.corridor.half_length_m
    both_beyond = abs(d_first) > half_length and abs(d_second) > half_length
    return both_beyond and d_first * d_second > 0


def _clamp_reverse_distance_to_tracked_band(
    robot_id: str,
    distance_m: float,
    position: tuple[float, float] | None,
    geometry: SceneGeometry | None,
) -> float:
    """Clamp a plain `reverse` leg's backup distance to stay inside `tracked_extent_m`.

    Freeze-blocking finding 4 (step-7a fix): a plain `reverse` had no
    awareness of where M1's verified tracking extent ends, reliably driving
    a robot already well outward on its own arm (e.g. mid-transit after a
    post-composite release) past it. Scoped to robots with a DECLARED arm
    only (`geometry.arms`), the same precondition `junction_recede_offset_m`
    uses -- a plain corridor scene with no arms has no axis convention to
    clamp against and is left untouched.

    Args:
        robot_id: The reversing robot.
        distance_m: The otherwise-computed backup distance.
        position: The robot's current `(x, y)`, or None if unknown.
        geometry: Declared scene geometry, or None.

    Returns:
        `distance_m` unchanged when `geometry`, `geometry.tracked_extent_m`,
        the robot's declared arm, or `position` is absent; otherwise the
        largest distance (never negative) that keeps the robot's post-backup
        progress along its own arm (`maneuver_geometry.recede_axis_offset_m`)
        at or inside `tracked_extent_m`.
    """
    if geometry is None or geometry.tracked_extent_m is None or position is None:
        return distance_m
    arm = (geometry.arms or {}).get(robot_id)
    if arm is None:
        return distance_m
    current_progress = recede_axis_offset_m(position, arm, geometry)
    headroom = geometry.tracked_extent_m - current_progress
    return round(max(0.0, min(distance_m, headroom)), 3)


def _reverse_refusal_actions(
    robot_ids: Sequence[str], duration_sec: float, reason: str
) -> list[dict[str, Any]]:
    # A refused reverse holds every involved robot on a short wait carrying
    # the refusal reason (the corridor same-side refusal's shape).
    return [
        {
            "robot_id": robot_id,
            "action": "temporary_wait",
            "parameters": {
                "duration_sec": duration_sec,
                "requested_strategy": "reverse",
                "reason": reason,
            },
        }
        for robot_id in robot_ids
    ]


class _ReverseGuardVerdict(NamedTuple):
    # `refused`: the hits that refuse the whole reverse (empty = dispatch it).
    # `shortened`: robot id -> (its original hit, the cut backup distance),
    # non-empty only when every blocked leg was cut and the cut legs re-swept
    # clear.
    refused: list[ReverseObstacleHit]
    shortened: dict[str, tuple[ReverseObstacleHit, float]]


def _floor_mm(value_m: float) -> float:
    # Floored, never rounded: a cut rounded up by under a millimetre would
    # end inside the grown box and fail its own re-sweep.
    return math.floor(value_m * 1000.0) / 1000.0


def _reverse_guard_legs(
    robot_ids: Sequence[str], snapshot: SnapshotFrame, geometry: SceneGeometry
) -> list[tuple[str, float]]:
    # Each robot's leg is the one `_ground_legacy` dispatches: the fixed
    # backup after the tracked-band clamp.
    legs: list[tuple[str, float]] = []
    for robot_id in robot_ids:
        state = snapshot.find_robot(robot_id)
        if state is None:
            continue
        legs.append(
            (
                robot_id,
                _clamp_reverse_distance_to_tracked_band(
                    robot_id, _FALLBACK_BACKUP_M, (state.x, state.y), geometry
                ),
            )
        )
    return legs


def _reverse_obstacle_verdict(
    robot_ids: Sequence[str],
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    params: GroundingParams | None,
    static_obstacles: Sequence[StaticObstacleInput],
) -> _ReverseGuardVerdict:
    # The reverse obstacle guard, shared by dispatch (`_ground_derived`), the
    # default plan and the plan audit so they cannot disagree. Without a
    # geometry there is no footprint to sweep.
    if (
        params is None
        or params.mode != "derived"
        or not params.reverse_obstacle_guard
        or geometry is None
        or not static_obstacles
    ):
        return _ReverseGuardVerdict([], {})
    legs = _reverse_guard_legs(robot_ids, snapshot, geometry)
    margin_m = escort_obstacle_margin_m(geometry, params)
    hits = reverse_obstacle_hits(legs, snapshot, static_obstacles, margin_m)
    if not hits or not params.reverse_obstacle_shorten:
        return _ReverseGuardVerdict(hits, {})
    # `clear_m` is the centre's travel to the face of the box ALREADY grown
    # by half_width + retreat_box_margin_m; 0.0 (starts inside, heading
    # deeper) never reaches the minimum. On ground truth the bodies touched
    # near that point anyway, hence the back-off (see GroundingParams). Any
    # leg short of the minimum keeps the strict refusal, with the original
    # hits, for the whole reverse.
    shortened: dict[str, tuple[ReverseObstacleHit, float]] = {}
    for hit in hits:
        cut_m = _floor_mm(hit.clear_m - params.reverse_shorten_backoff_m)
        if cut_m < params.reverse_min_useful_m:
            return _ReverseGuardVerdict(hits, {})
        shortened[hit.robot_id] = (hit, cut_m)
    cut_legs = [
        (robot_id, shortened[robot_id][1] if robot_id in shortened else distance_m)
        for robot_id, distance_m in legs
    ]
    if reverse_obstacle_hits(cut_legs, snapshot, static_obstacles, margin_m):
        return _ReverseGuardVerdict(hits, {})
    return _ReverseGuardVerdict([], shortened)


def _reverse_obstacle_refusal(
    robot_ids: Sequence[str],
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    params: GroundingParams | None,
    static_obstacles: Sequence[StaticObstacleInput],
) -> list[ReverseObstacleHit]:
    # The hits that refuse the reverse. A reverse the guard shortens is not
    # refused, so the default plan and the plan audit keep its reverse legs.
    return _reverse_obstacle_verdict(
        robot_ids, snapshot, geometry, params, static_obstacles
    ).refused


def _shorten_reverse_legs(
    command: dict[str, Any], shortened: Mapping[str, tuple[ReverseObstacleHit, float]]
) -> tuple[dict[str, Any], list[str]]:
    # Rewrites each shortened robot's `backup_distance_m` and returns one
    # `reverse=shortened` tag per cut leg, in action order, so a log tells a
    # shortened reverse from a refused (`reverse=infeasible`) or untouched one.
    actions: list[dict[str, Any]] = []
    tags: list[str] = []
    for action in command["actions"]:
        cut = shortened.get(action["robot_id"]) if action["action"] == "reverse" else None
        if cut is None:
            actions.append(action)
            continue
        hit, cut_m = cut
        from_m = action["parameters"]["backup_distance_m"]
        actions.append(
            {**action, "parameters": {**action["parameters"], "backup_distance_m": cut_m}}
        )
        tags.append(
            f"{REVERSE_SHORTENED_TAG}:{hit.robot_id}:{hit.obstacle_id}:{from_m:g}->{cut_m:g}"
        )
    return {**command, "actions": actions}, tags


def _yield_backout_obstacle_hit(
    snapshot: SnapshotFrame,
    yielder_id: str,
    passer_id: str | None,
    backup_m: float,
    geometry: SceneGeometry | None,
    params: GroundingParams | None,
    static_obstacles: Sequence[StaticObstacleInput],
) -> ReverseObstacleHit | None:
    # The yield back-out obstacle guard, shared by dispatch (`_ground_derived`),
    # the default plan (`_resolve_yield_outcome`) and the plan audit
    # (`_plan_problems`) so they cannot disagree. The leg is the one dispatch
    # sends: `backup_m` after every clamp (every candidate of a selection
    # shares it), along the stated backup line when dispatch states one
    # (`backup_facing_rad`, robot faces along it while backing), else along
    # the snapshot heading + pi, the line M4's `backup_line_hold` holds.
    if (
        params is None
        or params.mode != "derived"
        or not params.yield_backout_obstacle_guard
        or geometry is None
        or not static_obstacles
    ):
        return None
    state = snapshot.find_robot(yielder_id)
    if state is None:
        return None
    facing = (
        backup_line_facing(snapshot, yielder_id, passer_id, geometry)
        if params.dynamic_scene_arms
        else None
    )
    heading = (facing[0] if facing is not None else state.theta) + math.pi
    return backout_obstacle_hit(
        yielder_id,
        (state.x, state.y),
        heading,
        backup_m,
        static_obstacles,
        escort_obstacle_margin_m(geometry, params),
    )


def _yield_backout_refusal_reason(hit: ReverseObstacleHit) -> str:
    # Opens with "yield refused:" so M5 withholds the fan-out as it does every
    # other refused yield (`yield_refusal_fan_out`).
    return (
        f"yield refused: {hit.robot_id}'s back-out enters {hit.obstacle_id} after "
        f"{hit.clear_m:.3f} m ({backout_hits_obstacle_reason(hit)})"
    )


_ALIASED_STRATEGIES = frozenset({"convoy", "priority_override"})
# Goal bearings more than this far apart oppose each other (counter-flow).
_OPPOSED_BEARING_DEG = 90.0


class StrategyAlias(NamedTuple):
    """A `convoy` / `priority_override` decision mapped onto an ordered yield."""

    # The yield decision that is grounded in the original's place: its
    # `yield_robot` and full `crossing_order` (yielder last) are set.
    decision: CongestionDecision
    # The decided strategy, recorded as the `strategy=aliased:<strategy>` tag.
    requested_strategy: str


def resolve_strategy_alias(
    decision: CongestionDecision,
    snapshot: SnapshotFrame | None,
    *,
    geometry: SceneGeometry | None = None,
    priorities: Mapping[str, int] | None = None,
) -> StrategyAlias | None:
    """Map a `convoy` or `priority_override` decision onto the ordered yield.

    Neither strategy has a maneuver template of its own; both mean "one robot
    gives way, the rest pass in a stated order", which the single-yield
    primitive and M4's ordered release already execute (unified scene design,
    B2 and B3 grounding):

    - `convoy`: the yielder is the unique involved robot whose goal bearing
      opposes (> 90 degrees) every other involved robot's, while those others
      (at least two: the platoon) do not oppose each other. They cross in the
      decision's `crossing_order` when it is a valid permutation, else in
      queue order by distance to the gate (the corridor centre along its
      axis; the yielder without a geometry), ties by robot id.
    - `priority_override`: the beneficiary is the unique registry-max
      `priority` among the involved robots, which passes first; the robot
      below it yields. Only two involved robots can map: with more, every
      robot below the maximum would have to yield, which one yield cannot do.

    Args:
        decision: A validated decision.
        snapshot: The scene frame; `convoy` reads positions and goals from it.
        geometry: Declared scene geometry, locating the gate for queue order.
        priorities: M5's registry priorities; an absent robot is 0.

    Returns:
        The alias, or None when the decision uses neither strategy or no
        unique mapping exists (no unique counter-flow robot, a missing goal
        or position, no unique maximum priority, more than two robots). None
        leaves the decision to the legacy bounded wait tagged
        `strategy=unsupported`, the behaviour before the alias existed.
    """
    if not decision.congestion_detected or decision.strategy not in _ALIASED_STRATEGIES:
        return None
    involved = list(decision.involved_robots)
    if decision.strategy == "priority_override":
        levels = {rid: (priorities or {}).get(rid, 0) for rid in involved}
        if len(involved) != 2:
            return None
        top = max(levels.values())
        leaders = [rid for rid in involved if levels[rid] == top]
        if len(leaders) != 1:
            return None
        yielder = next(rid for rid in involved if rid != leaders[0])
        order = [leaders[0], yielder]
    else:
        if snapshot is None:
            return None
        states: dict[str, RobotStateInput] = {}
        for rid in involved:
            state = snapshot.find_robot(rid)
            if state is None or state.goal is None:
                return None
            states[rid] = state
        bearing = {
            rid: math.atan2(s.goal[1] - s.y, s.goal[0] - s.x)  # goal checked above
            for rid, s in states.items()
            if s.goal is not None
        }

        def opposed(a: str, b: str) -> bool:
            diff = abs(bearing[a] - bearing[b]) % (2 * math.pi)
            return math.degrees(min(diff, 2 * math.pi - diff)) > _OPPOSED_BEARING_DEG

        minority = [
            rid
            for rid in involved
            if len(involved) >= 3
            and all(opposed(rid, other) for other in involved if other != rid)
            and not any(
                opposed(a, b)
                for a in involved
                for b in involved
                if rid not in (a, b) and a < b
            )
        ]
        if len(minority) != 1:
            return None
        yielder = minority[0]
        platoon = [rid for rid in involved if rid != yielder]
        requested = [rid for rid in (decision.crossing_order or []) if rid != yielder]
        if sorted(requested) == sorted(platoon) and len(set(requested)) == len(platoon):
            passers = requested
        else:
            passers = sorted(
                platoon,
                key=lambda rid: (_gate_distance(states[rid], states[yielder], geometry), rid),
            )
        order = [*passers, yielder]
    aliased = decision.model_copy(
        update={"strategy": "yield", "yield_robot": yielder, "crossing_order": order}
    )
    return StrategyAlias(decision=aliased, requested_strategy=decision.strategy)


def _gate_distance(
    state: RobotStateInput, yielder: RobotStateInput, geometry: SceneGeometry | None
) -> float:
    if geometry is None:
        return math.hypot(state.x - yielder.x, state.y - yielder.y)
    coord = state.x if geometry.corridor.axis == "x" else state.y
    return abs(coord - geometry.corridor.center_m)


def _tag_alias(command: dict[str, Any], alias: StrategyAlias) -> dict[str, Any]:
    tags = [*command.get("degradations", []), f"strategy=aliased:{alias.requested_strategy}"]
    return validate_coordination_command({**command, "degradations": tags})


class _YieldFeasibility(NamedTuple):
    """Outcome of the feasibility gate: who yields, and why that changed."""

    robot_ids: list[str]
    grounded_from: str | None
    regrounded_reason: str | None
    refusal_reason: str | None


def _passer_relative_side(
    geometry: SceneGeometry,
    position: tuple[float, float],
    other: tuple[float, float],
    axis_index: int,
) -> float:
    # Retreat side away from `other` along the corridor: on the axis
    # coordinate, or along a heading lane's own heading (A20(2)).
    if geometry.lane_heading_rad is not None:
        return -1.0 if along_m(geometry, position) < along_m(geometry, other) else 1.0
    return -1.0 if position[axis_index] < other[axis_index] else 1.0


def _room_text(room_m: float | None) -> str:
    return "unbounded" if room_m is None else f"{room_m:.2f} m"


def _apply_yield_feasibility(
    robot_ids: list[str],
    robot_positions: dict[str, tuple[float, float]],
    static_obstacles: Sequence[StaticObstacleInput],
    geometry: SceneGeometry,
    mode: YieldFeasibilityMode,
) -> _YieldFeasibility:
    """Re-ground or refuse a yield whose named yielder cannot reach its park point.

    Each involved robot is scored as the candidate yielder: it would retreat to
    its own side of the corridor (away from the other robot), so the static
    obstacles beyond that corridor mouth bound how far back it can go. A robot
    with a declared junction arm is scored outward along that arm instead.

    Args:
        robot_ids: Involved robots, the decided yielder first.
        robot_positions: World-frame `(x, y)` in metres per robot id.
        static_obstacles: Fixed obstacles of the running scenario.
        geometry: Declared scene geometry.
        mode: `"swap"` may re-ground the yield to a feasible robot; `"refuse"`
            never swaps.

    Returns:
        The (possibly reordered) robot ids plus the provenance and reason
        strings the grounded command should carry.
    """
    axis_index = 0 if geometry.corridor.axis == "x" else 1
    # A dynamic lane is derived from one pair; any other involved robot's
    # retreat along it is undefined, so it is neither scored nor a swap
    # candidate (`SceneGeometry.lane_robots`). The view puts the lane's
    # anchor first, so the decided yielder is normally in the pair; when it
    # is not, every robot is scored as on a declared corridor.
    scored = list(robot_ids)
    lane = geometry.lane_robots
    if lane is not None and robot_ids[0] in lane:
        in_lane = [robot_id for robot_id in robot_ids if robot_id in lane]
        if len(in_lane) > 1:
            scored = in_lane
    if geometry.lane_heading_rad is not None and lane is not None and robot_ids[0] == lane[0]:
        # A heading lane (A20(2)) runs along its arriver's own heading: only
        # the arriver backs along it, and its partner is the node-handoff
        # occupant, which never yields. Scoring the partner along the
        # arriver's heading would swap the yield onto a robot M4 would back
        # along a different line.
        scored = [lane[0], lane[1]]
    positions = {
        robot_id: robot_positions.get(robot_id) for robot_id in scored
    }
    if any(position is None for position in positions.values()):
        # Without every position the retreat side is undefined; leave the
        # decision alone rather than swapping on a partial scene.
        return _YieldFeasibility(robot_ids, None, None, None)

    rooms: dict[str, float | None] = {}
    feasible: dict[str, bool] = {}
    for robot_id, position in positions.items():
        assert position is not None
        robot_geometry, arm_side = arm_geometry(geometry, robot_id)
        if arm_side is not None:
            side = arm_side
        else:
            # The retreat side is taken against the first other involved
            # robot, which is exact for the two-robot head-on scenes this gate
            # targets; a junction declares each robot's arm instead.
            other = next(positions[o] for o in scored if o != robot_id)
            assert other is not None
            side = _passer_relative_side(robot_geometry, position, other, axis_index)
        rooms[robot_id] = yield_retreat_room_m(position, side, static_obstacles, robot_geometry)
        feasible[robot_id] = yield_feasible(position, side, static_obstacles, robot_geometry)

    decided = robot_ids[0]
    if feasible[decided]:
        return _YieldFeasibility(robot_ids, None, None, None)
    if geometry.lane_heading_rad is not None and decided in scored:
        scored = [decided]

    required = required_room_m(geometry)
    shortfall = (
        f"{decided} has {_room_text(rooms[decided])} retreat room "
        f"< {required:.2f} m required"
    )
    if mode == "swap":
        # Ties break on involved_robots order; the two-robot head-on scenes
        # this gate was written for never offer more than one candidate.
        candidates = [robot_id for robot_id in scored[1:] if feasible[robot_id]]
        if candidates:
            chosen = candidates[0]
            reordered = [chosen] + [
                robot_id for robot_id in robot_ids if robot_id != chosen
            ]
            reason = f"yield re-grounded: {shortfall}; {chosen} feasible"
            return _YieldFeasibility(reordered, decided, reason, None)
        rooms_text = ", ".join(
            f"{robot_id} {_room_text(rooms[robot_id])}" for robot_id in scored
        )
        return _YieldFeasibility(
            robot_ids,
            None,
            None,
            f"yield refused: no feasible yielder ({rooms_text} retreat room "
            f"< {required:.2f} m required)",
        )
    return _YieldFeasibility(robot_ids, None, None, f"yield refused: {shortfall}")


def ground_reasoner_result(
    result: ReasonerResult,
    robot_positions: dict[str, tuple[float, float]] | None = None,
    geometry: SceneGeometry | None = None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    yield_feasibility_mode: YieldFeasibilityMode = "off",
    *,
    snapshot: SnapshotFrame | None = None,
    params: GroundingParams | None = None,
    retreat_choice: RetreatChoiceDecision | None = None,
    crossing_order: Sequence[str] | None = None,
    priorities: Mapping[str, int] | None = None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
    task_intents: Mapping[str, RobotTaskIntent] | None = None,
    hold_queued_crossers: bool = False,
    yield_counterflow_swap: bool = False,
) -> dict[str, Any]:
    """Convert a validated VLM decision into an executable coordination command.

    This is a small deterministic bridge until the full retrieval-backed M3
    grounder is restored. yield/reverse emit a bounded backward clearing
    maneuver (the yielding robot reverses to open a blocked aisle), temporary_wait
    cancels Nav2 goals, reroute forwards explicit waypoints when present, and the
    remaining semantic strategies degrade to a temporary wait rather than
    inventing unsafe motion. A `convoy` or `priority_override` decision that
    maps uniquely onto an ordered yield (`resolve_strategy_alias`) is grounded
    as that yield, in either mode, and tagged `strategy=aliased:<strategy>`;
    one that does not keeps the bounded wait.

    When `robot_positions` carries both yield participants, the yield distances
    are derived from where the robots actually are instead of the legacy
    constants sized for one assumed standoff pose. Deadlock onset is bimodal in
    this scenario — a nose-to-nose standoff near x=0 or a planner stall at ~1 m
    separation (observed 2026-09-16) — and fixed distances cannot suit both.

    When `geometry` is also supplied, the park point, sidestep and escort
    clearance are derived from that declared scene instead of the fallback
    constants above, so no scenario dimensions are hidden in M3. In that case a
    yield is refused — and degraded to a `temporary_wait` for every involved
    robot, like the remaining semantic strategies — when both robots already
    sit beyond the corridor on the same side, since the park point would then
    be on the far side and a reverse there would traverse the corridor instead
    of opening it.

    Everything above is the legacy mode: `params=None` or `params.mode ==
    "legacy"`, byte-identical to the grounder before the mode switch existed,
    whatever `snapshot` and `retreat_choice` say, for every command with at
    most one passer. A legacy yield with two or more passers (2026-09-28)
    also commands every passer in `crossing_order` for M4's ordered
    hold-until-last release (see `_ground_legacy`). With
    `params.mode == "derived"` the rev-8 Appendix A path runs instead (see
    `_ground_derived`): the snapshot replaces `robot_positions`, distances are
    feasibility-banded instead of clamped, the retreat is one of the ranked,
    swept-path-validated candidates, and the command carries a `degradations`
    list (tag vocabulary in `DEGRADATION_TAGS`).

    Args:
        result: Validated M2 reasoner output whose decision is grounded.
        robot_positions: Optional map of robot_id to world-frame `(x, y)` in
            metres, from the M5 scene snapshot. When it covers both the yielder
            and the passer, yield distances are scene-derived; otherwise the
            legacy fixed distances are used.
        geometry: Optional declared scene geometry (from M5 config). With it the
            yield park offset, sidestep and passer clearance are computed from
            the corridor, camera and robot dimensions; without it the fallback
            constants sized for head_on_deadlock apply.
        static_obstacles: Fixed obstacles of the running scenario, from M5
            config. Only read by the yield feasibility gate; an empty sequence
            makes that gate a no-op whatever `yield_feasibility_mode` says.
        yield_feasibility_mode: Whether a yield may be re-grounded away from the
            robot M2 named. `"off"` (the default) grounds it verbatim, `"swap"`
            hands the yield to a feasible involved robot when the named one is
            boxed in, `"refuse"` degrades to a temporary wait instead. The gate
            needs both `geometry` and `robot_positions` (in derived mode, the
            snapshot), and runs before any retreat candidate is generated.
        snapshot: Derived mode only: the scene frame every distance and
            candidate is derived from; `robot_positions` is ignored there. Must
            be the frame `prepare_retreat_selection` rendered stage 2 from, or
            the letters may name different poses. None (or a frame missing an
            involved robot) degrades a spatial strategy to a non-spatial wait.
        params: Grounding parameters and the mode switch; None means legacy.
        retreat_choice: Derived mode only: the parsed stage-2 answer. None or
            a letter that names no validated candidate grounds the top-ranked
            candidate instead, tagged `retreat=default:*`.
        crossing_order: Passing order for the non-yielders, overriding the
            decision's own. None reads `decision.crossing_order` (prompt-v2
            field; every involved robot) minus the grounded yielder. Must be a
            permutation of the involved robots minus the grounded yielder,
            else the involved-robots order is used (and tagged, in derived
            mode). Legacy mode reads it only for a yield with two or more
            passers.
        priorities: M5's registry priorities (robot id -> priority; absent
            means 0), which the prompt never sees. Read only to resolve a
            `priority_override` decision's beneficiary; None or empty leaves
            every command as it was before the field existed.
        goal_references: Robot id -> its CURRENT task node (M5's base-mission
            registry goal), read only by the node-handoff rule of
            `params.dynamic_scene_arms`; None uses the snapshot's goals.
        task_intents: Robot id -> M5 task intent (current task node, the
            next one, the dwell left), read only by the A26 retreat shield
            (`params.retreat_shield`); None scores bystanders on their
            snapshot goals alone.
        hold_queued_crossers: M5's `grounding_hold_queued_crossers`. Legacy
            mode with a `snapshot` and a plain single corridor only: a yield
            also holds every robot it does not name whose snapshot goal lies
            across the corridor, appended to its crossing order
            (`queued_crosser_outcome`), tagged `crossing_order=augmented:
            <id>:goal_across_corridor` per robot and listed on the yield as
            `queued_crossers_added`; or tagged `crossing_order=
            augment_withheld:...` when holding them would refuse the yield.
            False (the default) keeps every command byte-identical.
        yield_counterflow_swap: M5's `grounding_yield_counterflow_swap`. Same
            scope as `hold_queued_crossers`: a yield whose crossing order
            (with the hold's added robots) has a crosser on the yielder's park
            side is handed to another named robot whose crossers all start
            opposite it (`counterflow_yield_outcome`), recorded as
            `yield_robot_grounded_from` / `yield_regrounded_reason` on the
            yield and tagged `yield=counterflow_regrounded:<from>:<to>`; with
            no such robot the yield is refused (`yield refused: counterflow:
            ...`, tagged `yield=counterflow_refused:<id>`). False (the
            default) keeps every command byte-identical.

    Before grounding, the decision passes through the per-decision grounding
    view (`reasoning.rag.grounding_view.resolve_grounding_view`): declared
    parked robots (`geometry.parked_robots`) are dropped from its roles, and
    with `params.dynamic_scene_arms` a `yield`/`reverse` is grounded on
    geometry derived from `snapshot`. Both are off by default, and then the
    command is byte-identical; when either fires, its `grounding=...` tags
    are appended to the command's `degradations`. Under the same switch each
    escorted passer is given its goal-bearing escort heading, or its escort
    is dropped (`grounding_view.apply_escort_headings`), and each
    yield/reverse backup is marked `backup_line_hold` so M4 holds the
    backup's own start line, not the odom y=0 spawn line
    (`grounding_view.apply_backup_line_hold`); a derived yield on a dynamic
    view also states the line its retreat was swept along
    (`backup_facing_rad`, `backup_reference_yaw_rad`; prereg-v3 A25,
    `maneuver_geometry.backup_line_facing`), which M4 then holds instead.

    Returns:
        Schema-validated coordination command dict.

    Raises:
        CommandGroundingError: If the decision is empty, reports no congestion,
            or names an unsupported strategy, or if the built command fails
            schema validation.
    """
    alias = (
        None
        if result.decision is None
        else resolve_strategy_alias(
            result.decision, snapshot, geometry=geometry, priorities=priorities
        )
    )
    if alias is not None:
        # Executed exactly as the equivalent yield; only the tag differs.
        result = result.model_copy(update={"decision": alias.decision})
    view: GroundingView | None = None
    if result.decision is not None and result.decision.congestion_detected:
        view = resolve_grounding_view(
            result.decision, snapshot, geometry, params, goal_references
        )
        result = result.model_copy(update={"decision": view.decision})
        geometry = view.geometry
    if view is not None and view.refusal_reason is not None:
        # The dynamic view found no lane to ground the yield on (A14(iii)):
        # refused like a gate refusal, so M5's `refusal_no_action` withholds
        # it, and no room is read off the declared fallback geometry.
        command = _nonspatial_wait(
            result,
            view.decision,
            view.refusal_reason,
            [f"yield=infeasible:{view.refusal_reason}"],
        )
    elif params is not None and params.mode == "derived":
        command = _ground_derived(
            result,
            snapshot=snapshot,
            params=params,
            retreat_choice=retreat_choice,
            crossing_order=crossing_order,
            geometry=geometry,
            static_obstacles=static_obstacles,
            yield_feasibility_mode=yield_feasibility_mode,
            goal_references=goal_references,
        )
    else:
        counterflow = _NO_COUNTERFLOW
        model_yielder: str | None = None
        if (
            yield_counterflow_swap
            and snapshot is not None
            and result.decision is not None
            and result.decision.congestion_detected
        ):
            model_yielder = (resolve_robot_order(result.decision) or [None])[0]
            counterflow = counterflow_yield_outcome(
                result.decision,
                snapshot,
                geometry,
                static_obstacles,
                yield_feasibility_mode,
                crossing_order,
                hold_queued_crossers=hold_queued_crossers,
            )
            if counterflow.decision is not None:
                # Grounded as the feasible robot's yield; the rewritten
                # decision carries its full crossing order.
                result = result.model_copy(update={"decision": counterflow.decision})
                crossing_order = None
        queued = _NO_QUEUED_CROSSERS
        if (
            hold_queued_crossers
            and counterflow.refusal_reason is None
            and snapshot is not None
            and result.decision is not None
            and result.decision.congestion_detected
        ):
            queued = queued_crosser_outcome(
                result.decision,
                snapshot,
                geometry,
                static_obstacles,
                yield_feasibility_mode,
                crossing_order,
            )
        command = _ground_legacy(
            result,
            robot_positions,
            geometry,
            static_obstacles,
            yield_feasibility_mode,
            crossing_order=crossing_order,
            queued_crossers=queued.added,
            counterflow=counterflow,
        )
        queued_tags = [*counterflow_tags(counterflow, model_yielder), *queued_crosser_tags(queued)]
        if queued_tags:
            command = _with_degradations(
                command, [*command.get("degradations", []), *queued_tags]
            )
    if view is not None and view.tags:
        command = _with_degradations(command, [*command.get("degradations", []), *view.tags])
    command = apply_escort_headings(command, snapshot, geometry, params, goal_references)
    command = apply_backup_line_hold(command, params)
    # prereg-v3 A26: both off by default (same object back).
    command = apply_retreat_shield(command, snapshot, geometry, params, task_intents)
    command = apply_fresh_latch_fast_fail(command, params)
    return command if alias is None else _tag_alias(command, alias)


def _reroute_waypoints(geometry: SceneGeometry | None) -> list[dict[str, float]]:
    # The scene's declared detour (loop map) as M4's `waypoints` list; empty
    # (M4 re-sends the goal) for every scene that declares none, so the
    # command is byte-identical to the pre-loop-map grounder there.
    if geometry is None or geometry.reroute_waypoints is None:
        return []
    return [{"x": float(x), "y": float(y)} for x, y in geometry.reroute_waypoints]


def _legacy_passer_order(
    robot_ids: Sequence[str],
    decision: CongestionDecision,
    crossing_order: Sequence[str] | None,
) -> list[str]:
    # The robots after the (post-gate) yielder, in the requested crossing
    # order when one is given and is a permutation of them. Two robots have
    # one passer, so any order is moot there.
    rest = list(robot_ids[1:])
    if len(rest) < 2:
        return rest
    requested = crossing_order if crossing_order is not None else decision.crossing_order
    if requested is None:
        return rest
    candidate = [robot_id for robot_id in requested if robot_id != robot_ids[0]]
    if sorted(candidate) == sorted(rest) and len(set(candidate)) == len(rest):
        return candidate
    return rest


def _first_passer_refusal(
    yielder_id: str,
    passer_order: Sequence[str],
    robot_positions: dict[str, tuple[float, float]] | None,
) -> str | None:
    # The park side and the backup are computed away from passer_order[0],
    # which M4 treats as the standoff partner (escorted and pair-exempt from
    # the start). A queued robot named first would put the yielder's reverse
    # onto it, unguarded, or make it cross through the robot ahead of it. So
    # the first passer must be the passer nearest the yielder; anything else,
    # or an order that cannot be checked, is refused rather than reordered, so
    # the executed order is always the decided one.
    robots = [yielder_id, *passer_order]
    if robot_positions is None or any(r not in robot_positions for r in robots):
        return "yield refused: crossing order unverifiable without every robot's position"
    yx, yy = robot_positions[yielder_id]
    distance = {
        robot_id: math.hypot(robot_positions[robot_id][0] - yx, robot_positions[robot_id][1] - yy)
        for robot_id in passer_order
    }
    first = passer_order[0]
    if distance[first] > min(distance[r] for r in passer_order[1:]):
        return (
            f"yield refused: first passer {first} is not the passer nearest the "
            f"yielder {yielder_id}"
        )
    return None


# Queued corridor-crosser hold (2026-11-15, convoy counterflow; owner-approved
# fix (b) of docs/reports/2026-11-15-demo-campaign-results.md section 5.5).
# One tag per robot the grounder added to a legacy corridor yield, suffix
# `:<robot_id>:<reason>`; and one tag when robots qualified but holding them
# would have refused the model's yield, suffix `:<ids>:<refusal>`.
QUEUED_CROSSER_TAG = "crossing_order=augmented"
QUEUED_CROSSER_WITHHELD_TAG = "crossing_order=augment_withheld"
QUEUED_CROSSER_REASON = "goal_across_corridor"
# Edit-reason prefix of a plan leg substituted to `cross` because dispatch
# holds its robot as an added queued crosser; `plan_metrics` and scorers can
# separate these repairs by it, as `LANE_SCOPED_HOLD_PREFIX`.
QUEUED_CROSSER_PREFIX = "queued crosser hold:"
# Traceability key on the yield action (inert in M4, which reads parameters
# with `.get`); M5 lifts it to the artifact's `grounding_queued_crossers_added`.
QUEUED_CROSSERS_ADDED_KEY = "queued_crossers_added"


class QueuedCrosserOutcome(NamedTuple):
    """Which uncommanded corridor-crossers a legacy yield holds, and why not."""

    # Robots appended to the crossing order, nearest to the gate first.
    added: tuple[str, ...] = ()
    # Robots that qualified, whether or not they were added.
    candidates: tuple[str, ...] = ()
    # Set when candidates qualified but holding them would refuse the yield.
    withheld_reason: str | None = None


_NO_QUEUED_CROSSERS = QueuedCrosserOutcome()


def queued_crosser_outcome(
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    yield_feasibility_mode: YieldFeasibilityMode = "off",
    crossing_order: Sequence[str] | None = None,
) -> QueuedCrosserOutcome:
    """The robots a legacy corridor yield holds although the decision does not name them.

    A robot qualifies when the decision does not involve it and it stands
    outside the declared single corridor with its snapshot goal beyond the
    far mouth (`scene_geometry.traverses_corridor`): released, it would drive
    through the gate behind the passer. Qualifying robots are appended to the
    yield's passing order after the passer(s) the decision named, nearest to
    the gate first (ties by robot id), so `_ground_legacy` holds each on a
    linked wait exactly as if the decision had named it. The decision's own
    yielder, passer order, the feasibility gate, the corridor same-side check
    and the first-passer check all run unchanged: nothing is added when the
    yield the decision asks for is refused anyway, and nothing is added
    (`withheld_reason` set) when the extended order would fail the
    first-passer check that the named order passes.

    Args:
        decision: The (alias- and view-resolved) decision being grounded.
        snapshot: The decision frame; every robot's pose and goal.
        geometry: Declared scene geometry; anything but a plain single
            corridor (`scene_geometry.is_single_corridor`) adds nothing.
        static_obstacles: Fixed obstacles, for the feasibility gate.
        yield_feasibility_mode: The feasibility gate mode, as grounded.
        crossing_order: The caller's crossing-order override, as grounded.

    Returns:
        The outcome; empty unless the decision is a groundable yield.
    """
    if decision.strategy != "yield" or geometry is None or not is_single_corridor(geometry):
        return _NO_QUEUED_CROSSERS
    positions = {state.robot_id: (state.x, state.y) for state in snapshot.robots}
    robot_ids = resolve_robot_order(decision)
    if len(robot_ids) < 2 or any(robot_id not in positions for robot_id in robot_ids):
        return _NO_QUEUED_CROSSERS
    if yield_feasibility_mode != "off":
        gated = _apply_yield_feasibility(
            robot_ids, positions, static_obstacles, geometry, yield_feasibility_mode
        )
        if gated.refusal_reason is not None:
            return _NO_QUEUED_CROSSERS
        robot_ids = gated.robot_ids
    passer_order = _legacy_passer_order(robot_ids, decision, crossing_order)
    if len(passer_order) > 1 and _first_passer_refusal(robot_ids[0], passer_order, positions):
        return _NO_QUEUED_CROSSERS
    yielder_geometry = arm_geometry(geometry, robot_ids[0])[0]
    if _beyond_corridor_same_side(
        positions[robot_ids[0]], positions[passer_order[0]], yielder_geometry
    ):
        return _NO_QUEUED_CROSSERS
    queued = sorted(
        (
            state
            for state in snapshot.robots
            if state.robot_id not in robot_ids
            and traverses_corridor((state.x, state.y), state.goal, geometry)
        ),
        key=lambda state: (
            abs(along_m(geometry, (state.x, state.y)) - geometry.corridor.center_m),
            state.robot_id,
        ),
    )
    candidates = tuple(state.robot_id for state in queued)
    if not candidates:
        return _NO_QUEUED_CROSSERS
    refusal = _first_passer_refusal(robot_ids[0], [*passer_order, *candidates], positions)
    if refusal is not None:
        return QueuedCrosserOutcome(candidates=candidates, withheld_reason=refusal)
    return QueuedCrosserOutcome(added=candidates, candidates=candidates)


def queued_crosser_tags(outcome: QueuedCrosserOutcome) -> list[str]:
    """The degradation tags recording a queued-crosser outcome.

    Args:
        outcome: `queued_crosser_outcome`'s result.

    Returns:
        One `crossing_order=augmented:<id>:goal_across_corridor` tag per added
        robot, or one `crossing_order=augment_withheld:<ids>:<refusal>` tag;
        empty when no robot qualified.
    """
    if outcome.added:
        return [
            f"{QUEUED_CROSSER_TAG}:{robot_id}:{QUEUED_CROSSER_REASON}"
            for robot_id in outcome.added
        ]
    if outcome.withheld_reason is not None:
        return [
            f"{QUEUED_CROSSER_WITHHELD_TAG}:{','.join(outcome.candidates)}:"
            f"{outcome.withheld_reason}"
        ]
    return []


# Counterflow yielder feasibility (2026-11-15, convoy non-arrival; docs/
# reports/2026-11-15-convoy-non-arrival-and-yielder-feasibility.md). The
# legacy multi-passer template parks the yielder on its own side and escorts
# every passer through the gate to that side, past the park point; a crosser
# that starts on the yielder's side would cross the other way, through the
# first passer's exit. Swap tag suffix `:<from>:<to>`, refusal tag suffix
# `:<model yielder>`.
COUNTERFLOW_REGROUNDED_TAG = "yield=counterflow_regrounded"
COUNTERFLOW_REFUSED_TAG = "yield=counterflow_refused"


class CounterflowOutcome(NamedTuple):
    """Whether a legacy corridor yield is handed to another robot, or refused."""

    # The decision grounded in the model's place (yielder and full crossing
    # order rewritten), or None when nothing changes.
    decision: CongestionDecision | None = None
    grounded_from: str | None = None
    regrounded_reason: str | None = None
    refusal_reason: str | None = None


_NO_COUNTERFLOW = CounterflowOutcome()


def counterflow_crossers(
    yielder_id: str,
    passer_order: Sequence[str],
    positions: Mapping[str, tuple[float, float]],
    geometry: SceneGeometry,
) -> list[str]:
    """The crossers that start on the yielder's park side, outside the corridor.

    The park side is the side `_ground_legacy` parks the yielder on: away from
    the first passer along the corridor axis (`side = -1` when the yielder's
    coordinate is below the passer's). A crosser standing past the corridor
    mouth on that side crosses toward the passer's side, the opposite way to
    every passer escorted to the yielder's side, so it occupies their exit.
    Robots inside the corridor have no side and are not listed.

    Args:
        yielder_id: The yielder.
        passer_order: Every robot the yield sends through the gate, first
            passer first (named passers, then any added queued crossers).
        positions: World `(x, y)` per robot id; must cover the yielder and
            every listed passer.
        geometry: A plain single-corridor geometry.

    Returns:
        The listed crossers on the yielder's park side, in `passer_order`.
    """
    center = geometry.corridor.center_m
    half_length = geometry.corridor.half_length_m
    yielder_along = along_m(geometry, positions[yielder_id])
    side = -1.0 if yielder_along < along_m(geometry, positions[passer_order[0]]) else 1.0
    return [
        robot_id
        for robot_id in passer_order
        if (along_m(geometry, positions[robot_id]) - center) * side > half_length
    ]


def _counterflow_check(
    robot_ids: list[str],
    passer_order: list[str],
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    positions: Mapping[str, tuple[float, float]],
    geometry: SceneGeometry,
    hold_queued_crossers: bool,
) -> list[str] | None:
    # None when the yield with this yielder and passer order would not ground
    # anyway (the existing first-passer or corridor same-side refusal: left
    # to those checks); else the counterflow crossers of the order the
    # command would carry, the hold's added robots included.
    yielder = robot_ids[0]
    if len(passer_order) > 1 and _first_passer_refusal(yielder, passer_order, dict(positions)):
        return None
    if _beyond_corridor_same_side(positions[yielder], positions[passer_order[0]], geometry):
        return None
    extended = list(passer_order)
    if hold_queued_crossers:
        candidate = decision.model_copy(
            update={
                "yield_robot": yielder,
                "involved_robots": list(robot_ids),
                "crossing_order": [*passer_order, yielder],
            }
        )
        extended = [*passer_order, *queued_crosser_outcome(candidate, snapshot, geometry).added]
    return counterflow_crossers(yielder, extended, positions, geometry)


def counterflow_yield_outcome(
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    yield_feasibility_mode: YieldFeasibilityMode = "off",
    crossing_order: Sequence[str] | None = None,
    *,
    hold_queued_crossers: bool = False,
) -> CounterflowOutcome:
    """Hand a legacy corridor yield to a robot whose crossers all start opposite it.

    Acts only on a yield that would otherwise ground: the room gate (when
    on), the first-passer check and the corridor same-side check run first,
    unchanged, and a yield they refuse is left to them. When the grounded
    yielder's crossing order (named passers, then the hold's added robots when
    `hold_queued_crossers`) contains a robot on the yielder's park side
    (`counterflow_crossers`), each other robot the decision names is tried in
    `involved_robots` order: it must pass the room gate (when on), and with it
    as yielder, its passers ordered by distance to it (ties by id), the same
    checks and an empty counterflow set. The first that passes yields; with
    none, the yield is refused. Runtime state only: snapshot poses and goals,
    the declared corridor and the hold's own predicate.

    Args:
        decision: The (alias- and view-resolved) decision being grounded.
        snapshot: The decision frame.
        geometry: Declared scene geometry; anything but a plain single
            corridor (`scene_geometry.is_single_corridor`) changes nothing.
        static_obstacles: Fixed obstacles, for the room gate.
        yield_feasibility_mode: The room gate mode, as grounded.
        crossing_order: The caller's crossing-order override, as grounded.
        hold_queued_crossers: Whether the queued-crosser hold is on; its
            added robots then count as crossers.

    Returns:
        The rewritten decision with the model's yielder and the reason, a
        refusal reason, or the empty outcome when nothing changes.
    """
    if decision.strategy != "yield" or geometry is None or not is_single_corridor(geometry):
        return _NO_COUNTERFLOW
    positions = {state.robot_id: (state.x, state.y) for state in snapshot.robots}
    model_ids = resolve_robot_order(decision)
    if len(model_ids) < 2 or any(robot_id not in positions for robot_id in model_ids):
        return _NO_COUNTERFLOW
    robot_ids = model_ids
    if yield_feasibility_mode != "off":
        gated = _apply_yield_feasibility(
            robot_ids, positions, static_obstacles, geometry, yield_feasibility_mode
        )
        if gated.refusal_reason is not None:
            return _NO_COUNTERFLOW
        robot_ids = gated.robot_ids
    passer_order = _legacy_passer_order(robot_ids, decision, crossing_order)
    blocked = _counterflow_check(
        robot_ids, passer_order, decision, snapshot, positions, geometry, hold_queued_crossers
    )
    if not blocked:
        return _NO_COUNTERFLOW
    yielder = robot_ids[0]
    tried = [f"{yielder}: {', '.join(blocked)}"]
    for candidate in robot_ids[1:]:
        others = [robot_id for robot_id in robot_ids if robot_id != candidate]
        if yield_feasibility_mode != "off" and _apply_yield_feasibility(
            [candidate, *others], positions, static_obstacles, geometry, "refuse"
        ).refusal_reason is not None:
            tried.append(f"{candidate}: retreat room")
            continue
        cx, cy = positions[candidate]
        order = sorted(
            others,
            key=lambda rid: (math.hypot(positions[rid][0] - cx, positions[rid][1] - cy), rid),
        )
        candidate_blocked = _counterflow_check(
            [candidate, *order], order, decision, snapshot, positions, geometry,
            hold_queued_crossers,
        )
        if candidate_blocked is None:
            tried.append(f"{candidate}: refused by the corridor checks")
            continue
        if candidate_blocked:
            tried.append(f"{candidate}: {', '.join(candidate_blocked)}")
            continue
        rewritten = decision.model_copy(
            update={
                "yield_robot": candidate,
                "involved_robots": [candidate, *order],
                "crossing_order": [*order, candidate],
            }
        )
        reason = (
            f"yield re-grounded: counterflow: {yielder} parks on the side where "
            f"{', '.join(blocked)} wait to cross the other way; {candidate} feasible"
        )
        return CounterflowOutcome(rewritten, model_ids[0], reason, None)
    return CounterflowOutcome(
        refusal_reason=(
            "yield refused: counterflow: no yielder whose crossers all start on the "
            f"far side ({'; '.join(tried)})"
        )
    )


def counterflow_tags(outcome: CounterflowOutcome, model_yielder: str | None) -> list[str]:
    """The degradation tags recording a counterflow outcome.

    Args:
        outcome: `counterflow_yield_outcome`'s result.
        model_yielder: The model's grounded yielder, for the refusal tag.

    Returns:
        `yield=counterflow_regrounded:<from>:<to>` for a swap,
        `yield=counterflow_refused:<model yielder>` for a refusal, else empty.
    """
    if outcome.decision is not None:
        return [
            f"{COUNTERFLOW_REGROUNDED_TAG}:{outcome.grounded_from}:"
            f"{outcome.decision.yield_robot}"
        ]
    if outcome.refusal_reason is not None:
        return [f"{COUNTERFLOW_REFUSED_TAG}:{model_yielder}"]
    return []


def _ground_legacy(
    result: ReasonerResult,
    robot_positions: dict[str, tuple[float, float]] | None,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    crossing_order: Sequence[str] | None = None,
    queued_crossers: Sequence[str] = (),
    counterflow: CounterflowOutcome = _NO_COUNTERFLOW,
) -> dict[str, Any]:
    """Scenario-tuned pre-rev-8 bridge; its output is pinned byte-identical.

    Byte-identical for one passer (two robots). A yield with two or more
    passers (2026-09-28) commands every one of them: the yield carries the
    passing order and a clearance per passer for M4's ordered hold-until-last
    release, each passer gets a linked wait with its `linked_position`, and
    the backstops scale with the passers' escort budget.

    `queued_crossers` (`queued_crosser_outcome(...).added`; empty by
    default, byte-identical) are appended to a non-refused yield's passing
    order after the named passers and grounded like named passers. A refused
    yield's wait fan-out stays on the decision's own robots.

    `counterflow` (`counterflow_yield_outcome`; empty by default,
    byte-identical): `result` already carries its rewritten decision on a
    swap, recorded here as `yield_robot_grounded_from` and
    `yield_regrounded_reason` (the room gate's own keys) unless the room gate
    moved the yield itself; a refusal fans out as a refused yield.
    """
    decision = result.decision
    if decision is None or not decision.congestion_detected:
        raise CommandGroundingError("cannot ground an empty or non-congestion decision")

    robot_ids = resolve_robot_order(decision)
    yield_grounded_from: str | None = None
    yield_regrounded_reason: str | None = None
    yield_refusal_reason: str | None = None
    if (
        decision.strategy == "yield"
        and yield_feasibility_mode != "off"
        and geometry is not None
        and robot_positions is not None
        and len(robot_ids) > 1
    ):
        robot_ids, yield_grounded_from, yield_regrounded_reason, yield_refusal_reason = (
            _apply_yield_feasibility(
                robot_ids, robot_positions, static_obstacles, geometry, yield_feasibility_mode
            )
        )
    if counterflow.decision is not None and yield_grounded_from is None:
        yield_grounded_from = counterflow.grounded_from
        yield_regrounded_reason = counterflow.regrounded_reason
    if counterflow.refusal_reason is not None and yield_refusal_reason is None:
        yield_refusal_reason = counterflow.refusal_reason
    command_id = f"{result.request_id}-{decision.strategy}"
    # Set only by a tracked-band clamp that actually shortened a reverse;
    # empty keeps every other legacy command byte-identical (no key).
    clamp_tags: list[str] = []
    duration_sec = _LEGACY_WAIT_SEC
    # Fallback distance the yielding robot reverses, used when the caller
    # supplies no positions (and by `reverse`, which has no park target). Sized
    # for a nose-to-nose standoff near x=0: robots stop at ~0.3-0.45 m
    # separation inside the aisle, and 0.8 m parked the yielder only ~0.7 m from
    # the gap's west exit — close enough that its inflated footprint forced the
    # passer into a tight S-curve right at the 0.55 m gap mouth, where DWB
    # stalled in "Failed to make progress" loops (observed 2026-07-03 run 4).
    # 1.3 m parks it ~1.2 m clear of that exit. The scene-aware path below
    # replaces this with |yielder_x - park_x|.
    backup_distance_m = _FALLBACK_BACKUP_M
    # A straight backup alone re-deadlocks this scenario: the yielder stays on
    # the passer's line, and with min_distance_m=0.45 in the 1.2 m aisle the
    # passer cannot clear a centerline-parked yielder without tripping the
    # safety latch. The yielder therefore steps laterally off the centerline.
    # Expressed as a robot-frame lateral offset (positive = left), not an
    # absolute map pose: in head_on_deadlock.yaml both robots face each other
    # along x, so "step left" moves them to opposite sides of the aisle
    # regardless of which robot yields — no per-robot table or TF needed.
    # M4 executes it as a raw-cmd_vel turn-drive-turn (Nav2Adapter.sidestep);
    # the Nav2-planned pull-off it replaces stalled in DWB recovery loops
    # once motion BVH let the costmap see the other robot (2026-07-03).
    # 0.35 m keeps the yielder inside the wall clearance (aisle half-width
    # 0.6 m, inflated half-width ~0.19 m) while giving the passer 0.7 m of
    # centerline separation, above the 0.45 m safety threshold. This hand-sized
    # value is the fallback for callers without a `geometry`; with one, the same
    # number is derived by `scene_geometry.pull_off_lateral_m`.
    pull_off_lateral = 0.35
    # Upper-bound backstop for the yielder's hold, not the primary release:
    # M4 ends the hold the moment the passer's odometry shows it displaced
    # passer_clear_m since hold start (event-driven). A fixed 12 s hold
    # expired mid-traverse at low realtime factors and both robots re-entered
    # the aisle together (2026-07-03). 45 s covers a slow traverse with wide
    # margin; only reached if the passer never moves.
    yield_hold_sec = 45.0
    # The passer is DRIVEN through the gap by M4's raw-cmd_vel escort during
    # the hold (DWB could not transit the gap even with a widened free band —
    # ~0.01 m/s creep, H3 runs 4-7). The hold must only end once the passer is
    # fully PAST the parked yielder's x with margin, or the resuming yielder
    # crosses the still-approaching passer at <0.45 m separation and latches
    # both. These fallback values assume that same x=0 standoff (passer at
    # ~+0.25, yielder parked near x=-1.65, plus the 0.45 m safety radius);
    # the scene-aware path below replaces them with
    # |passer_coord - park_coord| + the passer clearance.
    passer_clear_m = 2.4
    passer_escort_distance_m = 2.4
    # Generous safety upper bound, not a motion-duration estimate (which was
    # wrong at any Isaac Sim realtime factor != 1). In the normal path the M4
    # command bus releases this wait the instant the linked yield reaches a
    # terminal status (event-driven); this constant is only reached if that
    # terminal-status signal is lost.
    passing_wait_sec = 120.0
    # Generous safety upper bound for the full yield cycle, used as
    # expected_resolution_time_sec. With M5 no longer expiring commands whose
    # robots are ACTIVE, this only bounds the PENDING/lost-dispatch case.
    yield_total_sec = 150.0

    if decision.strategy == "yield":
        park_coord: float | None = None
        park_axis: Literal["x", "y"] = "x"
        yield_refused = yield_refusal_reason is not None
        passer_order = _legacy_passer_order(robot_ids, decision, crossing_order)
        multi_passer = len(passer_order) > 1
        if multi_passer and not yield_refused:
            yield_refusal_reason = _first_passer_refusal(
                robot_ids[0], passer_order, robot_positions
            )
            yield_refused = yield_refusal_reason is not None
        added_crossers = [
            robot_id for robot_id in queued_crossers if robot_id not in robot_ids
        ] if not yield_refused else []
        if added_crossers:
            passer_order = [*passer_order, *added_crossers]
            multi_passer = True
        # Fallback per-passer clearance, replaced below from each passer's own
        # position when the scene is known.
        crossing_clear = [passer_clear_m] * len(passer_order)
        if not yield_refused and len(robot_ids) > 1 and robot_positions is not None:
            yielder_position = robot_positions.get(robot_ids[0])
            passer_position = robot_positions.get(passer_order[0])
            if yielder_position is not None and passer_position is not None:
                corridor_center = 0.0
                park_offset = PARK_ABS_X_M
                passer_clearance = PASSER_CLEARANCE_M
                axis_index = 0
                # A yielder with a declared junction arm parks outward along it.
                arm_side: float | None = None
                yielder_geometry = geometry
                if geometry is not None:
                    yielder_geometry, arm_side = arm_geometry(geometry, robot_ids[0])
                    park_axis = yielder_geometry.corridor.axis
                    axis_index = 0 if park_axis == "x" else 1
                    corridor_center = yielder_geometry.corridor.center_m
                    park_offset = park_offset_m(geometry)
                    passer_clearance = passer_clearance_m(geometry)
                    pull_off_lateral = round(pull_off_lateral_m(geometry), 3)
                yielder_coord = yielder_position[axis_index]
                passer_coord = passer_position[axis_index]
                if yielder_geometry is not None:
                    # The far park point would sit on the opposite side, so the
                    # reverse would traverse the whole corridor — refuse instead.
                    yield_refused = _beyond_corridor_same_side(
                        yielder_position, passer_position, yielder_geometry
                    )
                    if yield_refused:
                        yield_refusal_reason = (
                            "yield refused: both robots outside the corridor on "
                            "the same side; a reverse would traverse it"
                        )
                if not yield_refused:
                    # Park on the yielder's own side of the corridor, away
                    # from the passer, so the two never swap sides mid-maneuver.
                    if arm_side is not None:
                        side = arm_side
                    else:
                        side = -1.0 if yielder_coord < passer_coord else 1.0
                    park_coord = round(corridor_center + side * park_offset, 3)

                    def _travel(passer_id: str, passer_xy: tuple[float, float]) -> float:
                        # Past the parked yielder along its axis, or out of the
                        # junction for a passer on a crossing arm.
                        if geometry is None:
                            return abs(passer_xy[axis_index] - park_coord)
                        parked_xy = (park_coord, park_coord)  # only the axis coord is read
                        return passer_travel_m(
                            passer_id, passer_xy, parked_xy, geometry, robot_ids[0]
                        )

                    already_parked = (yielder_coord - park_coord) * side >= 0.0
                    # A yielder already past the park point must not reverse
                    # further away from the aisle; MIN_BACKUP_M is just enough
                    # of a nudge for M4's reverse leg to report progress.
                    backup_distance_m = (
                        MIN_BACKUP_M
                        if already_parked
                        else round(
                            _clamp(abs(yielder_coord - park_coord), MIN_BACKUP_M, MAX_BACKUP_M),
                            3,
                        )
                    )
                    escort_m = round(
                        _clamp(
                            _travel(passer_order[0], passer_position) + passer_clearance,
                            MIN_ESCORT_M,
                            MAX_ESCORT_M,
                        ),
                        3,
                    )
                    passer_clear_m = escort_m
                    passer_escort_distance_m = escort_m
                    if multi_passer:
                        # Unclamped above: MAX_ESCORT_M sizes ONE passer
                        # against the 45 s hold; a queued passer can be
                        # farther, and a clamped clearance would end its
                        # crossing before it is past the parked yielder. The
                        # hold scales with the budget below instead.
                        for position, passer_id in enumerate(passer_order):
                            position_xy = robot_positions.get(passer_id)
                            if position_xy is None:
                                continue
                            crossing_clear[position] = round(
                                max(
                                    MIN_ESCORT_M,
                                    _travel(passer_id, position_xy) + passer_clearance,
                                ),
                                3,
                            )
        if yield_refused:
            actions = [
                {
                    "robot_id": robot_id,
                    "action": "temporary_wait",
                    "parameters": {
                        "duration_sec": duration_sec,
                        "requested_strategy": "yield",
                        "reason": yield_refusal_reason,
                    },
                }
                for robot_id in robot_ids
            ]
        else:
            yield_parameters: dict[str, Any] = {
                "backup_distance_m": backup_distance_m,
                "hold_sec": yield_hold_sec,
                "pull_off_lateral_m": pull_off_lateral,
                "reason": decision.root_cause,
            }
            if yield_grounded_from is not None:
                # Provenance for the decision trace: without it a reader of the
                # command cannot tell M2 named this yielder from M3 picking it.
                yield_parameters["yield_robot_grounded_from"] = yield_grounded_from
                yield_parameters["yield_regrounded_reason"] = yield_regrounded_reason
            if park_coord is not None:
                # Traceability only: M4 derives the backup from
                # backup_distance_m and reads parameters with .get, so the
                # extra keys are inert there. park_x_m predates the
                # axis-aware geometry and stays for the x-axis scenarios (and
                # tooling) that already read it.
                if park_axis == "x":
                    yield_parameters["park_x_m"] = park_coord
                if geometry is not None:
                    yield_parameters["park_axis"] = park_axis
                    yield_parameters["park_coord_m"] = park_coord
            if multi_passer:
                budget = _passer_budget(crossing_clear)
                yield_parameters["hold_sec"] = round(yield_hold_sec * budget, 1)
                passing_wait_sec = round(passing_wait_sec * budget, 1)
                yield_total_sec = round(yield_total_sec * budget, 1)
                passer_clear_m = crossing_clear[0]
                passer_escort_distance_m = crossing_clear[0]
            if len(robot_ids) > 1:
                yield_parameters["passer_robot_id"] = passer_order[0]
                yield_parameters["passer_clear_m"] = passer_clear_m
                yield_parameters["passer_escort_distance_m"] = passer_escort_distance_m
            if multi_passer:
                yield_parameters["crossing_order"] = list(passer_order)
                yield_parameters["crossing_clear_m"] = list(crossing_clear)
                yield_parameters["crossing_escort_m"] = list(crossing_clear)
            if added_crossers:
                yield_parameters[QUEUED_CROSSERS_ADDED_KEY] = list(added_crossers)
            actions = [
                {
                    "robot_id": robot_ids[0],
                    "action": "yield",
                    "parameters": yield_parameters,
                },
            ]
            if multi_passer:
                # Every ordered passer is suppressed until M4's chain releases
                # it (linked_position = its place in crossing_order).
                actions.extend(
                    {
                        "robot_id": passer_id,
                        "action": "temporary_wait",
                        "parameters": {
                            "duration_sec": passing_wait_sec,
                            "linked_position": position,
                        },
                    }
                    for position, passer_id in enumerate(passer_order)
                )
            elif len(robot_ids) > 1:
                # Suppress the passing robot so M5 does not dispatch a
                # competing command while the aisle is still blocked. The M4
                # command bus releases this wait the moment the linked yield
                # reaches a terminal status (event-driven); passing_wait_sec
                # only bounds the case where that release signal is lost.
                actions.append(
                    {
                        "robot_id": robot_ids[1],
                        "action": "temporary_wait",
                        "parameters": {"duration_sec": passing_wait_sec},
                    }
                )
    elif decision.strategy == "reverse":
        reverse_refused = False
        if len(robot_ids) > 1 and robot_positions is not None and geometry is not None:
            first_position = robot_positions.get(robot_ids[0])
            second_position = robot_positions.get(robot_ids[1])
            if first_position is not None and second_position is not None:
                reverse_refused = _beyond_corridor_same_side(
                    first_position, second_position, geometry
                )
        if reverse_refused:
            actions = _reverse_refusal_actions(
                robot_ids,
                duration_sec,
                "reverse refused: both robots outside the corridor on "
                "the same side; backing up would re-enter it",
            )
        else:
            actions = []
            for robot_id in robot_ids:
                clamped_m = _clamp_reverse_distance_to_tracked_band(
                    robot_id,
                    backup_distance_m,
                    robot_positions.get(robot_id) if robot_positions else None,
                    geometry,
                )
                if clamped_m != backup_distance_m:
                    # Forcing-audit A5a: the clamp rewrites the leg after the
                    # decision; tag it so the artifact shows the change.
                    clamp_tags.append(
                        f"reverse=clamped_tracked_band:{robot_id}:"
                        f"{backup_distance_m:g}->{clamped_m:g}"
                    )
                actions.append(
                    {
                        "robot_id": robot_id,
                        "action": "reverse",
                        "parameters": {"backup_distance_m": clamped_m},
                    }
                )
    elif decision.strategy == "temporary_wait":
        actions = [
            {
                "robot_id": robot_id,
                "action": "temporary_wait",
                "parameters": {"duration_sec": duration_sec},
            }
            for robot_id in robot_ids
        ]
    elif decision.strategy == "reroute":
        # Asymmetric: first robot navigates, remaining robots wait long enough
        # for it to clear the contested zone. Sending all robots simultaneously
        # causes them to approach each other and re-collide immediately.
        clearance_wait_sec = 15.0
        actions = [
            {
                "robot_id": robot_ids[0],
                "action": "reroute",
                "parameters": {"waypoints": _reroute_waypoints(geometry)},
            }
        ] + [
            {
                "robot_id": robot_id,
                "action": "temporary_wait",
                "parameters": {"duration_sec": clearance_wait_sec},
            }
            for robot_id in robot_ids[1:]
        ]
    elif decision.strategy in {"convoy", "priority_override", "junction_clear"}:
        # `junction_clear` (prereg-v2 build-order step 5): LEGACY mode has no
        # feasibility bands to stage a recede-then-yield sequence against, so
        # it gets the same non-spatial wait fan-out every strategy this
        # bridge has no specific case for already gets -- never the
        # `CommandGroundingError` an actually-unsupported strategy raises.
        actions = [
            {
                "robot_id": robot_id,
                "action": "temporary_wait",
                "parameters": {
                    "duration_sec": duration_sec,
                    "requested_strategy": decision.strategy,
                },
            }
            for robot_id in robot_ids
        ]
    else:
        raise CommandGroundingError(f"unsupported strategy: {decision.strategy}")

    resolution_sec = (
        yield_total_sec if decision.strategy == "yield" and not yield_refused else duration_sec
    )
    command: dict[str, Any] = {
        "command_id": command_id,
        "actions": actions,
        "expected_resolution_time_sec": resolution_sec,
        "fallback": "stop",
    }
    if clamp_tags:
        command["degradations"] = clamp_tags
    return validate_coordination_command(command)


# Derived-mode degradation tags and the measurement-plan cause each one counts
# toward ("Measurement plan" in the rev-8 research design); None marks a
# convention or provenance marker that is not one of those causes. Emitted tags
# may carry a free-text suffix after the key; see `degradation_cause`.
DEGRADATION_TAGS: dict[str, str | None] = {
    # No snapshot, or a snapshot missing an involved robot: a spatial strategy
    # (yield, reverse) cannot be verified and runs as a non-spatial wait.
    "distances=unavailable": "no_snapshot",
    # Gate refusal, park point or backup/escort requirement outside its band.
    # Also the yield back-out obstacle guard's refusal
    # (`yield=infeasible:backout_hits_obstacle:<robot>:<obstacle>:<clear m>`).
    "yield=infeasible": "infeasible_geometry",
    # The legacy reverse template's corridor same-side refusal.
    "reverse=infeasible": "infeasible_geometry",
    # Forcing-audit A5a: the tracked-band clamp (`_clamp_reverse_distance_to_
    # tracked_band`) shortened a reverse leg below the computed backup;
    # suffix `:<robot_id>:<from>-><to>` in metres. Provenance, not a cause:
    # the clamp is M3 safety machinery, never a model output.
    "reverse=clamped_tracked_band": None,
    # Reverse guard shortening (`GroundingParams.reverse_obstacle_shorten`):
    # a blocked backup leg was cut to the length the obstacle sweep clears
    # and the reverse was dispatched; suffix `:<robot_id>:<obstacle_id>:
    # <from>-><to>` in metres. Provenance, not a cause: the reverse ran.
    REVERSE_SHORTENED_TAG: None,
    # convoy / priority_override with no unique mapping onto the ordered
    # yield (`resolve_strategy_alias`): the legacy templates run a bounded
    # wait. Not a measurement-plan cause.
    "strategy=unsupported": None,
    # Provenance: a convoy / priority_override decision grounded as the
    # ordered yield it maps onto (`resolve_strategy_alias`); decisions with
    # these strategies do not pool across the alias commit.
    "strategy=aliased": None,
    # The backup is feasible but every retreat candidate failed the sweep.
    "retreat=no-valid-candidate": "infeasible_geometry",
    # A stage-2 letter naming no validated candidate.
    "retreat=default:invalid_label": "invalid_label",
    # No stage-2 answer reached grounding: the caller records why (timeout,
    # parse failure, a text-only condition, or Arm B, whose answer this IS).
    "retreat=default:no_choice": None,
    # Under a dynamic-arms view no candidate survived the box sweep at the
    # clearance-minimum backup, and a deeper in-band backup did
    # (`prepare_retreat_selection`). Suffix `:<from>-><to>` in metres.
    # Provenance: the grounded backup is still a validated candidate.
    "retreat=deepened": None,
    # prereg-v3 A28(ii), owner ruling 2026-10-16: with
    # `GroundingParams.escort_park_clearance`, a candidate whose escort leg
    # would pass within `min_distance_m` of its park point was dropped before
    # stage 2 (`filter_escort_park_candidates`). Suffix `:<label>:<passer>:
    # <clearance m>`, the label being the candidate's generation label before
    # the survivors were re-lettered. Provenance: the grounded yield is a
    # surviving candidate; when none survives the cause is the
    # `yield=infeasible:escort_hits_park:...` tag that follows.
    "retreat=escort_park_filtered": None,
    # Escort obstacle guard (2026-11-15, demo take m5D_t01_a1): with
    # `GroundingParams.escort_obstacle_guard`, a candidate whose escort leg
    # would enter a declared static obstacle grown by the robot's half-width
    # plus `retreat_box_margin_m` was dropped before stage 2
    # (`filter_escort_park_candidates`). Suffix `:<label>:<passer>:
    # <obstacle>:<clear m>`, the clear length being how far the passer could
    # drive before entering the grown box; labels as for
    # `escort_park_filtered`. Provenance: when none survives the cause is
    # the `yield=infeasible:escort_hits_obstacle:...` tag that follows.
    "retreat=escort_obstacle_filtered": None,
    # A supplied crossing order that is not a permutation of the non-yielders.
    "order=default:non_permutation": "non_permutation_order",
    # Three or more robots with no explicit crossing order: involved-robots
    # order was used. Convention markers, not measurement-plan causes.
    "order=implicit": None,
    # Forcing-audit A4: the decision DID give a `crossing_order`, but a
    # `junction_clear` yield-axis / plain-yield-fallback rebuild
    # (`_as_yield_decision`) discarded it, so the implicit order ran. Kept
    # apart from `order=implicit` ("none given") so repaired-order metrics
    # do not count a discarded model order as an absent one.
    "order=discarded_yield_axis": None,
    # J1 same-axis filter (v2-branch divergence from the v1-frozen Arm B,
    # design study 2026-09-29): a robot held opposite a same-axis partner
    # also in the order was dropped from it instead of leading it (see
    # `_junction_same_axis_order`). Provenance, not a measurement-plan cause
    # -- the order was never a model output.
    "order=junction_same_axis": None,
    # v3 S1 dynamic lane view: robots outside the lane conflict (neither the
    # lane partner nor inside the yielder's swept corridor,
    # `maneuver_geometry.lane_conflict_robot_ids`) were dropped from the
    # crossing order and hold on an unlinked wait instead. Suffix: the
    # dropped ids, comma-joined. Provenance, not a measurement-plan cause.
    "order=lane_scoped": None,
    # Queued corridor-crosser hold (`queued_crosser_outcome`, 2026-11-15):
    # an uncommanded robot whose goal lies across the corridor was appended
    # to the yield's crossing order on a linked wait (suffix `:<id>:
    # goal_across_corridor`), or holding the qualifying robots would have
    # refused the model's yield, so none was added (suffix `:<ids>:
    # <refusal>`). Provenance: M3 added these roles, the model did not.
    "crossing_order=augmented": None,
    "crossing_order=augment_withheld": None,
    # Counterflow yielder feasibility (2026-11-15, `counterflow_yield_outcome`,
    # legacy single corridor): M3 handed the model's yield to another named
    # robot whose crossers all start opposite it (suffix `:<from>:<to>`;
    # provenance), or refused it because no named robot qualified (suffix
    # `:<model yielder>`).
    "yield=counterflow_regrounded": None,
    "yield=counterflow_refused": "infeasible_geometry",
    "roles=legacy-convention": None,
    # Provenance: the feasibility gate grounded a different yielder than M2
    # named (scored pre-gate, prereg amendments).
    "yield_robot=regrounded": None,
    # Provenance (prereg-v3 A15(iv), footprint view + swap gate): the
    # gate-kept yielder had no executable retreat (backup, sweep or escort
    # infeasible) and its partner did, so the partner yields. Suffix
    # `:<from>-><to>`. When neither has one the yield is refused instead
    # (`yield=infeasible:yield refused: no executable retreat ...`).
    "yield_robot=sweep_regrounded": None,
    "yield=no-passer": None,
    # `junction_clear` phase markers (`ground_junction_clear_phases`):
    # provenance of which phase a dispatched command represents, not a
    # measurement-plan cause -- the phasing is M3/M5 machinery, never a
    # model output.
    "junction_clear=recede": None,
    "junction_clear=cross": None,
    # The geometry declares no recede precondition (no cross-axis candidate,
    # or no `junction_recede_offset_m` target): degraded to plain `yield`
    # ("v1 behavior... single yield or no-op", M5 spec section).
    "junction_clear=fallback:no_candidates": None,
    # Loudness guard (step-6 coordinator ruling): `junction_clear` grounded
    # without BOTH `junction_recede_offset_m` and `junction_backup_
    # clearance_m` (J2) declared -- emitted on the `no_candidates` fallback
    # when a field is the reason (never when a declared-but-empty chi
    # ranking is), and on every phase/fallback command when the composite
    # proceeds with J2 still undeclared, grounding the shipped 1.7 m
    # head-on clearance instead of the study's junction-scoped number (the
    # unsolved-row silent failure build-order step 5 found). Suffix names
    # the missing field(s): `:missing=junction_recede_offset_m`,
    # `:missing=junction_backup_clearance_m`, or both comma-joined.
    # Provenance only: the tag never changes which numbers are grounded.
    "junction_geometry=shipped_unsolved": None,
    # Provenance of the per-decision grounding view (`reasoning.rag.
    # grounding_view`), never a measurement-plan cause. v3 S2: a declared
    # parked robot M2 named was dropped from the roles (suffix `:<id>`, plus
    # `:untracked` when it was not in the snapshot), was kept because it sat
    # off its declared pose (`parked_displaced:<id>`), or every involved robot
    # was parked so nothing was dropped (`parked_only:<ids>`).
    "grounding=parked_excluded": None,
    "grounding=parked_displaced": None,
    "grounding=parked_only": None,
    # v3 S1 dynamic arms (`GroundingParams.dynamic_scene_arms`): which
    # snapshot geometry the decision was grounded on (`:lane:<axis>`,
    # `:crossing`), or why the declared one was kept (`:ambiguous`, a
    # `reverse` only since A14(iii); `:unavailable`), or that the yielder
    # faces away from its partner (`:rear_inconsistent:<id>`). A14(iii)/
    # A15(iv), yield only: an ambiguous-heading passer lent the pair's
    # bearing axis (`:bearing_lane:<id>:<deg off axis>`), or a yield refused
    # with no room measured (`:ambiguous_refused:<id>:<deg off axis>` per
    # ambiguous robot, `:parallel_refused:<a>,<b>:<deg across the lane>`);
    # the refusal itself carries the `yield=infeasible` cause.
    "grounding=dynamic_arms": None,
    # Node handoff: `<arriver>-><occupant>`; `_regrounded:<named>-><arriver>`
    # when M2 had named another yielder.
    "grounding=node_handoff": None,
    "grounding=node_handoff_regrounded": None,
    # A lane-conflict yielder facing away from its partner swapped with the
    # partner that faces it: `<named>-><grounded>`; a lane `reverse` left a
    # robot facing away from its partner out of the reversing set: `<id>`.
    "grounding=rear_regrounded": None,
    "grounding=rear_exempt": None,
    # A15(iv) bearing-axis fallback: a yielder with an ambiguous heading
    # handed the yield to its lane-aligned partner that faces it:
    # `<named>-><grounded>`.
    "grounding=heading_regrounded": None,
    # prereg-v3 A11(iii): an escorted passer whose goal-bearing heading
    # could not be derived (`grounding_view.derive_escort_heading`): the
    # yield's escort was dropped and its passers go under Nav2. Suffix
    # `:<passer>:<reason>`.
    "grounding=escort_off": None,
    # prereg-v3 A26(i) retreat shield (`retreat_shield.apply_retreat_shield`):
    # a bystander outside the command whose task-intent path crosses the
    # derived yield's retreat corridor holds on an unlinked wait. Suffix
    # `:<id>`, one tag per shielded robot. Provenance, not a cause.
    "grounding=retreat_shield": None,
    # `plan_dispatch_mismatch_visibility` (M5, default off): a dispatched
    # command contradicts the accepted plan's leg (`reasoning.rag.
    # plan_dispatch_mismatch`). Suffix `:<strategy>:<robot|yielder|passer|
    # order>:<planned>-><dispatched>`. Recorded only in the artifact's
    # `plan_dispatch_mismatch.tags`, never in a command's `degradations`.
    # Provenance, not a cause.
    "plan=overridden": None,
    # Stage-1 parser tags for the prompt-v2 optional decision fields, recorded
    # on `ReasonerDiagnostics.decision_degradations`; merged here so one
    # `degradation_cause` covers the whole breakdown.
    **DECISION_DEGRADATION_TAGS,
}

def degradation_cause(tag: str) -> str | None:
    """Map one emitted degradation tag to its measurement-plan cause.

    Args:
        tag: An entry of a derived command's `degradations` list.

    Returns:
        The cause (`no_snapshot`, `infeasible_geometry`, `invalid_label`,
        `non_permutation_order`), or None for a convention/provenance marker.

    Raises:
        KeyError: If the tag matches no key of `DEGRADATION_TAGS`.
    """
    for key in sorted(DEGRADATION_TAGS, key=len, reverse=True):
        if tag == key or tag.startswith(f"{key}:"):
            return DEGRADATION_TAGS[key]
    raise KeyError(f"unknown degradation tag: {tag!r}")


def _junction_geometry_missing_fields(geometry: SceneGeometry | None) -> list[str]:
    """Which of the two step-6 goal-table fields `geometry` fails to declare.

    `geometry is None` counts as both missing: with no declared geometry at
    all there is no `junction_recede_offset_m` pocket and no
    `junction_backup_clearance_m` (J2) override to miss separately.

    Args:
        geometry: Declared scene geometry, or None.

    Returns:
        `[]` when both fields are declared; otherwise the missing field
        name(s), `junction_recede_offset_m` before `junction_backup_clearance_m`.
    """
    if geometry is None:
        return ["junction_recede_offset_m", "junction_backup_clearance_m"]
    missing = []
    if geometry.junction_recede_offset_m is None:
        missing.append("junction_recede_offset_m")
    if geometry.junction_backup_clearance_m is None:
        missing.append("junction_backup_clearance_m")
    return missing


def junction_clear_declared(geometry: SceneGeometry | None) -> bool:
    """Whether `geometry` declares what `junction_clear`'s recede phase needs.

    The scene-level precondition of `_ground_derived`'s `junction_clear`
    branch: a declared recede pocket (`junction_recede_offset_m`) and at least
    one declared arm off `corridor.axis` (`_junction_recede_candidates` can
    return no robot otherwise). Without both, every `junction_clear` decision
    falls back to a plain yield on the declared geometry
    (`junction_clear=fallback:no_candidates`), whatever the robots' poses.

    Args:
        geometry: Declared scene geometry, or None.

    Returns:
        True when both are declared.
    """
    if geometry is None or geometry.junction_recede_offset_m is None:
        return False
    return any(arm.axis != geometry.corridor.axis for arm in (geometry.arms or {}).values())


def groundable_strategies(
    geometry: SceneGeometry | None, params: GroundingParams | None
) -> tuple[str, ...]:
    """The decision strategies M3 can ground as themselves on this scene, in enum order.

    The one source of truth for the M2 prompt's offered strategy set
    (`ReasonerRequest.offered_strategies`), shared with the grounder through
    `junction_clear_declared`. Only `junction_clear` depends on the scene: its
    composite is derived-mode only and needs declared recede geometry. Every
    other strategy is kept, including `convoy` and `priority_override`, which
    ground as an aliased yield only when `resolve_strategy_alias` finds a
    unique mapping in the scene, and as a bounded wait otherwise.

    Args:
        geometry: The declared scene geometry M3 grounds with.
        params: M3's grounding params; None counts as legacy mode.

    Returns:
        Every non-`none` strategy token, minus `junction_clear` unless
        `params.mode == "derived"` and `junction_clear_declared(geometry)`.
    """
    tokens = [
        token
        for token in get_args(CongestionDecision.model_fields["strategy"].annotation)
        if token != "none"
    ]
    derived = params is not None and params.mode == "derived"
    if not (derived and junction_clear_declared(geometry)):
        tokens.remove("junction_clear")
    return tuple(tokens)


def _shipped_unsolved_tag(missing_fields: Sequence[str]) -> str:
    """The loudness guard's degradation tag, naming the missing field(s).

    Args:
        missing_fields: Non-empty output of `_junction_geometry_missing_fields`.

    Returns:
        `junction_geometry=shipped_unsolved:missing=<field,field,...>`.
    """
    return f"junction_geometry=shipped_unsolved:missing={','.join(missing_fields)}"


_SPATIAL_STRATEGIES = frozenset({"yield", "reverse", "junction_clear"})
# Step a dynamic-view backup deepens by when no retreat candidate survives the
# box sweep (`prepare_retreat_selection`): one centimetre, finer than the box
# margin it serves, so the deepened backup overshoots the depth it needs by
# under 1 cm. The band's 1.5 m span bounds it at 150 sweeps.
_DEEPEN_STEP_M = 0.01
# Matches the legacy grounder's non-spatial wait; kept separate so the legacy
# body stays verbatim.
_NONSPATIAL_WAIT_SEC = 8.0


class YieldRoles(BaseModel):
    """Who yields and in what order the rest cross, after the feasibility gate."""

    model_config = ConfigDict(frozen=True)

    # Involved robots with the grounded yielder first (the gate may reorder).
    robot_ids: list[str]
    crossing_order: list[str]
    grounded_from: str | None = None
    regrounded_reason: str | None = None
    # Set when no executable yield exists; the command is a wait fan-out.
    refusal_reason: str | None = None
    degradations: list[str]
    # Involved robots a dynamic lane view left out of `crossing_order`
    # (`order=lane_scoped`): not passers, so not in the escort chain, but
    # still held by the command like any involved robot.
    off_lane: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _omit_empty_off_lane(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Roles are dumped into the flags-off goldens; without a lane view
        # the dump is byte-identical to one written before the field existed.
        data = handler(self)
        if not data.get("off_lane"):
            data.pop("off_lane", None)
        return data

    @property
    def yielder_id(self) -> str:
        """The robot that yields."""
        return self.robot_ids[0]


class DroppedCandidate(BaseModel):
    """One retreat candidate the escort/park filter dropped, per violating escort leg.

    prereg-v3 A29 item (ii): the provenance `escort_park_filtered` carries
    as a tag string, structured so the stage-2 record can show what stage 2
    was not offered. A candidate with two violating legs yields two entries.
    """

    model_config = ConfigDict(frozen=True)

    # The candidate's label before the survivors were re-lettered.
    label: str = Field(min_length=1)
    # The park point the clearance was measured from (world frame, metres,
    # rounded to 3 dp as the yield parameters carry it).
    x: float
    y: float
    passer_id: str = Field(min_length=1)
    # Point-to-segment distance from the park point to the passer's escort
    # leg, in metres; below `min_distance_m` by construction.
    clearance_m: float
    reason: Literal["escort_hits_park"] = ESCORT_HITS_PARK_REASON


class RetreatSelection(BaseModel):
    """Stage-2 inputs: the derived backup and the ranked candidate set."""

    model_config = ConfigDict(frozen=True)

    yielder_id: str
    crossing_order: list[str]
    backup: Derivation
    # Best first: `candidates[0]` is the stage-2 default, the stage-2
    # fallback, and Arm B's stage-2 answer.
    candidates: list[RetreatCandidate]
    # The clearance-minimum backup when `backup` was deepened past it
    # because no candidate survived the box sweep there; None otherwise.
    deepened_from_m: float | None = None
    # `filter_escort_park_candidates`' drops, best-ranked first, as
    # `<label>:<passer>:<clearance m>` per violating escort leg (labels from
    # before the re-lettering); empty when nothing was dropped.
    escort_park_filtered: list[str] = Field(default_factory=list)
    # The best-ranked dropped candidate's `escort_hits_park:<passer>:<m>`
    # reasons: the yield's infeasibility cause when nothing survived, as the
    # backstop would have named them for the default candidate. Empty when
    # the escort obstacle guard dropped a better-ranked candidate.
    escort_park_infeasible: list[str] = Field(default_factory=list)
    # The same drops as `escort_park_filtered`, structured (A29 item (ii)).
    escort_park_dropped: list[DroppedCandidate] = Field(default_factory=list)
    # The escort obstacle guard's drops, best-ranked first, as
    # `<label>:<passer>:<obstacle>:<clear m>` per blocked escort leg (labels
    # from before the re-lettering); empty when nothing was dropped.
    escort_obstacle_filtered: list[str] = Field(default_factory=list)
    # `escort_hits_obstacle:<passer>:<obstacle>:<m>` reasons of the
    # best-ranked dropped candidate when the guard dropped it (else empty):
    # the yield's infeasibility cause when nothing survived.
    escort_obstacle_infeasible: list[str] = Field(default_factory=list)


def _junction_same_axis_order(
    order: list[str], yielder_id: str, geometry: SceneGeometry
) -> list[str]:
    """Drop a crossing robot held opposite a same-axis partner in the order.

    J1 (v2-branch divergence from the v1-frozen Arm B; design study
    2026-09-29, "Arm B classification against where the waiting robots are
    held"): two robots held on the same declared arm axis but opposite sides
    cannot both be given a `passer_travel_m` exit without one running
    through the other -- a crossing-axis exit leaves via the far mouth of
    the robot's own corridor, straight past whoever is parked at that
    mouth's opposite end (the study's IB10 escort-through-partner defect,
    0.000 m). Filtering is scoped to exactly that pattern, not to "any robot
    off the yielder's axis": a robot already on the yielder's own axis is
    never dropped, and a cross-axis robot keeps its place unless its own
    same-axis, opposite-side partner is also in the order. That is why a
    legitimate cross-axis passer (e.g. the `bottleneck_merge` T-junction,
    whose yielder's arm is perpendicular to its only passer, with no
    opposite-side partner on that passer's axis) is untouched, while the
    four-way's held N-S pair -- mutually opposite on their own axis, both
    off the yielder's axis -- drop out together.

    Args:
        order: Crossing order with the yielder already excluded.
        yielder_id: The robot that yields.
        geometry: Declared scene geometry.

    Returns:
        `order` unchanged when the yielder has no declared arm, or no robot
        in it has an opposite-side same-axis partner also present.
    """
    arms = geometry.arms or {}
    yielder_arm = arms.get(yielder_id)
    if yielder_arm is None:
        return order

    def has_opposite_partner(robot_id: str) -> bool:
        arm = arms.get(robot_id)
        if arm is None:
            return False
        return any(
            other_id != robot_id
            and arms.get(other_id) is not None
            and arms[other_id].axis == arm.axis
            and arms[other_id].side == -arm.side
            for other_id in order
        )

    return [
        robot_id
        for robot_id in order
        if arms.get(robot_id) is None
        or arms[robot_id].axis == yielder_arm.axis
        or not has_opposite_partner(robot_id)
    ]


def _junction_recede_candidates(
    decision: CongestionDecision, geometry: SceneGeometry
) -> list[str]:
    """The `junction_clear` recede set: involved robots off the yield axis.

    Interpretation (prereg-v2 build-order step 5; not settled by name in
    either spec): `geometry.corridor.axis` is the scene's declared primary
    yield axis (the single corridor an ordinary `yield` decision already
    grounds along, per `test_shipped_single_corridor_grounds_no_north_south_
    yield`); a recede candidate is an involved robot with a declared arm on
    the OTHER axis. This makes the axis a structural precondition, not
    something chi chooses between: chi (`maneuver_geometry.
    rank_recede_candidates`) only orders robots WITHIN this set (never a
    yield-axis robot against it), so a symmetric D_SPACE across axes can
    never make chi pick an E-W robot over the N-S cross pair by itself.

    Args:
        decision: A `junction_clear` decision.
        geometry: Declared scene geometry.

    Returns:
        Involved robots whose declared arm axis differs from
        `geometry.corridor.axis`, in `decision.involved_robots` order.
        Empty when `geometry.arms` is unset or no involved robot has a
        cross-axis arm.
    """
    arms = geometry.arms or {}
    corridor_axis = geometry.corridor.axis
    return [
        robot_id
        for robot_id in decision.involved_robots
        if (arm := arms.get(robot_id)) is not None and arm.axis != corridor_axis
    ]


def _junction_yield_axis_robots(
    decision: CongestionDecision, geometry: SceneGeometry
) -> list[str]:
    """The `junction_clear` yield set: involved robots on the yield axis.

    Complements `_junction_recede_candidates`: an involved robot with no
    declared arm, or whose declared arm matches `geometry.corridor.axis`, is
    on the yield axis and runs the ordinary single-yield resolution once the
    recede set has cleared.

    Args:
        decision: A `junction_clear` decision.
        geometry: Declared scene geometry.

    Returns:
        Involved robots not returned by `_junction_recede_candidates`, in
        `decision.involved_robots` order.
    """
    recede = set(_junction_recede_candidates(decision, geometry))
    return [robot_id for robot_id in decision.involved_robots if robot_id not in recede]


def resolve_yield_roles(
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    *,
    geometry: SceneGeometry | None = None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    yield_feasibility_mode: YieldFeasibilityMode = "off",
    crossing_order: Sequence[str] | None = None,
    params: GroundingParams | None = None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> YieldRoles:
    """Resolve the yielder and crossing order of a yield decision.

    The same steps derived-mode grounding runs, exposed so a caller can learn
    the grounded yielder before rendering stage 2 for it: `yield_robot` (or
    the first involved robot, tagged `roles=legacy-convention`), then the
    yield feasibility gate on the snapshot positions, then the crossing
    order, then the junction same-axis filter (v2-branch divergence from the
    v1-frozen Arm B; a no-op when `geometry.arms` is unset), then the lane
    scope (a dynamic lane view only: robots outside the lane conflict,
    `maneuver_geometry.lane_conflict_robot_ids`, move from the order to
    `off_lane`, the lane partner first, tagged `order=lane_scoped:<ids>`),
    then the corridor same-side refusal.

    Under a dynamic view (`geometry.rear_room_band == "footprint"`) in
    `"swap"` mode with derived-mode `params`, one more step runs (prereg-v3
    A15(iv)): the room gate scores only the room behind the park point, so
    it can keep a yielder whose derived yield then degrades to an empty
    `reroute` (backup, retreat sweep or escort infeasible,
    `_derived_reroute_reason`). The first passer is then tried as the
    yielder: its heading must back it up along its own retreat axis
    (`grounding_view.backup_follows_retreat`, M4 backs along -heading), it
    must not be the view's node-handoff occupant (rule 1's exempt passer,
    `SceneGeometry.handoff_occupant`), and the gate (in `"refuse"` mode, so
    it never swaps back) and the same three checks must pass for it. It
    yields if they do (tagged `yield_robot=sweep_regrounded:<from>-><to>`);
    otherwise the yield is refused with both reasons. Stage 2, the default
    plan and the command resolve roles through here on the same view, so
    they see the same yielder (Arm B's shadow grounds on the declared
    geometry, where this step never runs).

    The A28(ii) escort/park filter (`params.escort_park_clearance`,
    prereg-v3 A29 item (i)) enters only the partner's check: a partner none
    of whose candidates clears its park point has no executable retreat,
    exactly like a partner with no sweep survivor. The kept yielder's own
    trigger reads the unfiltered selection, so a kept yielder whose
    candidates are all filtered still grounds the escort_hits_park reroute
    (A29's recorded outcome), never a partner retry.

    Args:
        decision: A congestion decision with `strategy == "yield"`.
        snapshot: Scene frame supplying the robot positions.
        geometry: Declared scene geometry; the gate and the same-side refusal
            need it.
        static_obstacles: Fixed obstacles the gate scores retreat room against.
        yield_feasibility_mode: The gate mode (`"off"`, `"swap"`, `"refuse"`).
        crossing_order: Explicit passing order for the non-yielders, or None to
            use `decision.crossing_order` minus the grounded yielder (when the
            decision carries one).
        params: Grounding parameters; under a lane view they bound the lane
            conflict behind the yielder (`lane_conflict_robot_ids`). Every
            caller grounding the same decision must pass the same value, or
            stage 2, the plan and the command see different orders.
        goal_references: Robot id -> current task node, as handed to the
            grounder; read only by the partner's escort/park filter.

    Returns:
        The roles, with `refusal_reason` set when no yield is executable.

    Raises:
        ValueError: If the decision's strategy is not `yield`.
    """
    roles = _resolve_gated_roles(
        decision,
        snapshot,
        geometry=geometry,
        static_obstacles=static_obstacles,
        yield_feasibility_mode=yield_feasibility_mode,
        crossing_order=crossing_order,
        params=params,
    )
    if roles.refusal_reason is not None or not _partner_retry_applies(
        yield_feasibility_mode, params, geometry
    ):
        return roles
    assert params is not None and geometry is not None  # narrowed by the domain check
    failure = _derived_reroute_reason(
        snapshot, roles, params, geometry, static_obstacles, escort_park=False
    )
    if failure is None:
        return roles
    return _sweep_regrounded_roles(
        decision,
        snapshot,
        roles,
        failure,
        geometry=geometry,
        static_obstacles=static_obstacles,
        crossing_order=crossing_order,
        params=params,
        goal_references=goal_references,
    )


# The partner retry's two outcomes, as `_sweep_regrounded_roles` writes them
# and `_plan_yield_verdict` reads them back (prereg-v3 A16(v)).
_SWEEP_REGROUNDED_TAG = "yield_robot=sweep_regrounded"
_ESCORT_PARK_FILTERED_TAG = "retreat=escort_park_filtered"
_ESCORT_OBSTACLE_FILTERED_TAG = "retreat=escort_obstacle_filtered"
_NO_EXECUTABLE_RETREAT = "yield refused: no executable retreat"
# Every layer that hands the yield to another robot tags it
# `<layer>_regrounded:<from>-><to>` (prereg-v3 A17); only the plan verdict's
# reason text reads this, never its yielder.
_REGROUNDED_MARK = "_regrounded:"


def _partner_retry_applies(
    yield_feasibility_mode: YieldFeasibilityMode,
    params: GroundingParams | None,
    geometry: SceneGeometry | None,
) -> bool:
    # `resolve_yield_roles`' A15(iv) domain: a dynamic footprint view, the
    # `swap` gate and derived-mode params.
    return (
        yield_feasibility_mode == "swap"
        and params is not None
        and params.mode == "derived"
        and geometry is not None
        and geometry.rear_room_band == "footprint"
    )


def _sweep_regrounded_roles(
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    roles: YieldRoles,
    failure: str,
    *,
    geometry: SceneGeometry,
    static_obstacles: Sequence[StaticObstacleInput],
    crossing_order: Sequence[str] | None,
    params: GroundingParams,
    goal_references: Mapping[str, tuple[float, float]] | None,
) -> YieldRoles:
    # `resolve_yield_roles`' A15(iv) step: the gate-kept yielder has no
    # executable retreat (`failure`); try its first passer instead. The
    # partner's retreat is the filtered one dispatch would ground (A29 (i)).
    kept = roles.yielder_id
    partner = roles.crossing_order[0]
    partner_failure: str | None = None
    partner_state = snapshot.find_robot(partner)
    axes = retreat_axes(snapshot, partner, kept, geometry)
    if partner == geometry.handoff_occupant:
        partner_failure = f"{partner} is the node-handoff occupant, which never yields"
    elif partner_state is None or axes is None:
        partner_failure = f"{partner} is not in the snapshot"
    elif not backup_follows_retreat(partner_state, axes.retreat):
        partner_failure = f"{partner} would back up off its retreat axis"
    else:
        swapped = CongestionDecision.model_validate(
            {
                **decision.model_dump(),
                "involved_robots": [partner, *(r for r in roles.robot_ids if r != partner)],
                "yield_robot": partner,
            }
        )
        swapped_order = (
            None
            if crossing_order is None
            else [kept if robot_id == partner else robot_id for robot_id in crossing_order]
        )
        second = _resolve_gated_roles(
            swapped,
            snapshot,
            geometry=geometry,
            static_obstacles=static_obstacles,
            yield_feasibility_mode="refuse",
            crossing_order=swapped_order,
            params=params,
        )
        if second.refusal_reason is not None:
            partner_failure = second.refusal_reason.removeprefix("yield refused: ")
        else:
            second_failure = _derived_reroute_reason(
                snapshot,
                second,
                params,
                geometry,
                static_obstacles,
                escort_park=True,
                goal_references=goal_references,
            )
            if second_failure is not None:
                partner_failure = f"{partner} {second_failure}"
            else:
                legacy = [d for d in roles.degradations if d == "roles=legacy-convention"]
                return YieldRoles(
                    robot_ids=second.robot_ids,
                    crossing_order=second.crossing_order,
                    grounded_from=roles.grounded_from or kept,
                    regrounded_reason=(
                        f"yield re-grounded: {kept} {failure}; {partner} has an "
                        "executable retreat"
                    ),
                    degradations=[
                        *legacy,
                        *second.degradations,
                        f"{_SWEEP_REGROUNDED_TAG}:{kept}->{partner}",
                    ],
                    off_lane=second.off_lane,
                )
    refusal = f"{_NO_EXECUTABLE_RETREAT} ({kept} {failure}; {partner_failure})"
    return YieldRoles(
        robot_ids=roles.robot_ids,
        crossing_order=roles.crossing_order,
        grounded_from=roles.grounded_from,
        regrounded_reason=roles.regrounded_reason,
        refusal_reason=refusal,
        degradations=[*roles.degradations, f"yield=infeasible:{refusal}"],
        off_lane=roles.off_lane,
    )


def _resolve_gated_roles(
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    *,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    crossing_order: Sequence[str] | None,
    params: GroundingParams | None,
) -> YieldRoles:
    # `resolve_yield_roles` up to and including the same-side refusal.
    if decision.strategy != "yield":
        raise ValueError(f"yield roles need a yield decision, got {decision.strategy!r}")
    degradations: list[str] = []
    if decision.yield_robot is None:
        degradations.append("roles=legacy-convention")
    robot_ids = resolve_robot_order(decision)
    if len(robot_ids) < 2:
        degradations.append("yield=no-passer")
        return YieldRoles(
            robot_ids=robot_ids,
            crossing_order=[],
            refusal_reason="yield refused: no other involved robot to pass",
            degradations=degradations,
        )

    positions = {state.robot_id: (state.x, state.y) for state in snapshot.robots}
    grounded_from: str | None = None
    regrounded_reason: str | None = None
    if yield_feasibility_mode != "off" and geometry is not None:
        robot_ids, grounded_from, regrounded_reason, refusal = _apply_yield_feasibility(
            robot_ids, positions, static_obstacles, geometry, yield_feasibility_mode
        )
        if refusal is not None:
            degradations.append(f"yield=infeasible:{refusal}")
            return YieldRoles(
                robot_ids=robot_ids,
                crossing_order=robot_ids[1:],
                refusal_reason=refusal,
                degradations=degradations,
            )
        if grounded_from is not None:
            degradations.append("yield_robot=regrounded")

    order = list(robot_ids[1:])
    if crossing_order is None and decision.crossing_order is not None:
        # The decision orders every involved robot; the grounded (post-gate)
        # yielder is dropped here so a gate swap cannot turn a valid model
        # order into a non-permutation.
        crossing_order = [rid for rid in decision.crossing_order if rid != robot_ids[0]]
    if crossing_order is not None:
        if sorted(crossing_order) == sorted(order) and len(set(crossing_order)) == len(order):
            order = list(crossing_order)
        else:
            degradations.append("order=default:non_permutation")
    elif len(order) > 1:
        degradations.append("order=implicit")

    if geometry is not None:
        # J1, v2-branch divergence from the v1-frozen Arm B (design study
        # 2026-09-29, "Arm B classification against where the waiting robots
        # are held"; prereg-v2-design.md Prerequisites item 2). Scoped to one
        # pattern, not "cross-axis from the yielder": see
        # `_junction_same_axis_order`.
        filtered_order = _junction_same_axis_order(order, robot_ids[0], geometry)
        if filtered_order != order:
            degradations.append("order=junction_same_axis")
            order = filtered_order

    off_lane: list[str] = []
    in_lane = lane_conflict_robot_ids(snapshot, robot_ids[0], order, geometry, params)
    if in_lane is not None and in_lane != order:
        # v3 S1: a dynamic lane says nothing about a robot outside its
        # conflict. As a passer it would join the escort chain (one heading
        # it cannot derive drops the lane passer's escort too,
        # `grounding_view.apply_escort_headings`) and hold the yielder for a
        # crossing it never makes. The lane partner leads: the lane, the
        # retreat side and the escort are all derived from that pair.
        off_lane = [rid for rid in order if rid not in in_lane]
        lane = geometry.lane_robots if geometry is not None else None
        partner = next((rid for rid in in_lane if lane is not None and rid in lane), None)
        order = (
            in_lane if partner is None else [partner, *(r for r in in_lane if r != partner)]
        )
        degradations.append(f"order=lane_scoped:{','.join(off_lane)}")

    if not order:
        degradations.append("yield=no-passer")
        return YieldRoles(
            robot_ids=robot_ids,
            crossing_order=[],
            grounded_from=grounded_from,
            regrounded_reason=regrounded_reason,
            refusal_reason=(
                "yield refused: every involved robot is paired against a "
                "same-axis partner holding the opposite side"
            ),
            degradations=degradations,
        )

    if geometry is not None:
        yielder_position = positions.get(robot_ids[0])
        passer_position = positions.get(order[0])
        if (
            yielder_position is not None
            and passer_position is not None
            and _beyond_corridor_same_side(
                yielder_position, passer_position, arm_geometry(geometry, robot_ids[0])[0]
            )
        ):
            refusal = (
                "yield refused: both robots outside the corridor on "
                "the same side; a reverse would traverse it"
            )
            degradations.append(f"yield=infeasible:{refusal}")
            return YieldRoles(
                robot_ids=robot_ids,
                crossing_order=order,
                grounded_from=grounded_from,
                regrounded_reason=regrounded_reason,
                refusal_reason=refusal,
                degradations=degradations,
                off_lane=off_lane,
            )

    return YieldRoles(
        robot_ids=robot_ids,
        crossing_order=order,
        grounded_from=grounded_from,
        regrounded_reason=regrounded_reason,
        degradations=degradations,
        off_lane=off_lane,
    )


def prepare_retreat_selection(
    frame: SnapshotFrame,
    yielder_id: str,
    crossing_ids: Sequence[str],
    params: GroundingParams,
    *,
    geometry: SceneGeometry | None = None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
) -> RetreatSelection:
    """Derive the backup distance and the ranked retreat candidates.

    Deterministic in its inputs, so rendering stage 2 from this selection and
    grounding the answer later against the same frame see the same letters.

    Args:
        frame: Current scene snapshot.
        yielder_id: Robot that retreats (after the feasibility gate; see
            `resolve_yield_roles`).
        crossing_ids: Robots that will cross, in passing order.
        params: Geometry parameters.
        geometry: Declared scene geometry, or None.
        static_obstacles: Fixed obstacles the candidates' swept paths are
            checked against under a dynamic-arms view
            (`generate_retreat_candidates`).

    Under a dynamic-arms view (`geometry.rear_room_band == "footprint"`),
    when no candidate survives at the clearance-minimum backup, the backup
    deepens in `_DEEPEN_STEP_M` steps through the same feasible set
    (`derive_backup_distance(at_least_m=...)`, so every deeper value still
    clears every crossing robot and stays in `params.backup_band_m`) until
    one does; `deepened_from_m` then records the minimum. A box beside the
    retreat (S1's A55-E gate jaws) is cleared by backing past it rather than
    refusing the yield: the room behind is bounded by the yield gate, not by
    this depth. Declared geometry never deepens (its sweep checks no box).

    Returns:
        Selection with `candidates` ranked best-first; empty candidates when
        the backup is infeasible or nothing survives the sweep at any
        in-band depth tried.
    """
    order = list(crossing_ids)
    backup = derive_backup_distance(frame, yielder_id, order, params, geometry=geometry)
    if not backup.feasible or backup.value_m is None:
        return RetreatSelection(
            yielder_id=yielder_id, crossing_order=order, backup=backup, candidates=[]
        )
    passer_id = order[0] if order else None
    candidates = generate_retreat_candidates(
        frame,
        yielder_id,
        backup.value_m,
        params,
        geometry=geometry,
        passer_id=passer_id,
        static_obstacles=static_obstacles,
    )
    deepened_from_m: float | None = None
    if not candidates and geometry is not None and geometry.rear_room_band == "footprint":
        depth = backup.value_m
        while True:
            deeper = derive_backup_distance(
                frame,
                yielder_id,
                order,
                params,
                geometry=geometry,
                at_least_m=depth + _DEEPEN_STEP_M,
            )
            if not deeper.feasible or deeper.value_m is None:
                break
            depth = deeper.value_m
            candidates = generate_retreat_candidates(
                frame,
                yielder_id,
                depth,
                params,
                geometry=geometry,
                passer_id=passer_id,
                static_obstacles=static_obstacles,
            )
            if candidates:
                deepened_from_m = backup.value_m
                backup = deeper
                break
    yielder = frame.find_robot(yielder_id)
    axes = retreat_axes(frame, yielder_id, passer_id, geometry)
    if yielder is None or axes is None:
        return RetreatSelection(
            yielder_id=yielder_id, crossing_order=order, backup=backup, candidates=[]
        )
    ranked = rank_candidates(
        candidates, math.atan2(axes.retreat[1], axes.retreat[0]), (yielder.x, yielder.y)
    )
    return RetreatSelection(
        yielder_id=yielder_id,
        crossing_order=order,
        backup=backup,
        candidates=ranked,
        deepened_from_m=deepened_from_m,
    )


def _park_point(candidate: RetreatCandidate) -> tuple[float, float]:
    # The park point exactly as the yield parameters carry it.
    return (round(candidate.x, 3), round(candidate.y, 3))


def _candidate_escort(
    snapshot: SnapshotFrame,
    yielder_id: str,
    crossing_order: Sequence[str],
    candidate: RetreatCandidate,
    params: GroundingParams,
    geometry: SceneGeometry | None,
) -> tuple[Derivation, list[float] | None]:
    # The first passer's escort and, for two or more passers, every passer's
    # clearance (escort) for this candidate's park point; `crossing_clear` is
    # None for one passer or an infeasible escort. M4 reuses the first
    # passer's clearance for every later one otherwise, so each queued passer
    # gets its own, as the legacy multi-passer yield does.
    escort = derive_escort_distance(
        snapshot,
        crossing_order[0],
        (candidate.x, candidate.y),
        params,
        geometry=geometry,
        yielder_id=yielder_id,
    )
    if not escort.feasible or len(crossing_order) < 2:
        return escort, None
    crossing_clear = [escort.value_m]
    for robot_id in crossing_order[1:]:
        queued = derive_queued_passer_clearance(
            snapshot,
            robot_id,
            (candidate.x, candidate.y),
            params,
            geometry=geometry,
            yielder_id=yielder_id,
        )
        crossing_clear.append(queued.value_m if queued.value_m is not None else escort.value_m)
    return escort, crossing_clear


def _escort_park_legs(
    yielder_id: str,
    yield_parameters: dict[str, Any],
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    params: GroundingParams,
    goal_references: Mapping[str, tuple[float, float]] | None,
) -> list[EscortLeg]:
    # prereg-v3 A28(ii), shared by the candidate filter and the post-selection
    # backstop.
    final = _dispatched_escort_parameters(
        yielder_id, yield_parameters, snapshot, geometry, params, goal_references
    )
    return escort_park_violations(yielder_id, final, snapshot, geometry, params.min_distance_m)


def _dispatched_escort_parameters(
    yielder_id: str,
    yield_parameters: dict[str, Any],
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    params: GroundingParams,
    goal_references: Mapping[str, tuple[float, float]] | None,
) -> dict[str, Any]:
    # The headings, the turn cap and any dropped escort come from the same
    # `apply_escort_headings` pass `ground_reasoner_result` runs on the
    # finished command, so a leg swept from these is the dispatched one.
    return apply_escort_headings(
        {"actions": [{"robot_id": yielder_id, "action": "yield", "parameters": yield_parameters}]},
        snapshot,
        geometry,
        params,
        goal_references,
    )["actions"][0]["parameters"]


def _escort_obstacle_legs(
    yielder_id: str,
    yield_parameters: dict[str, Any],
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    params: GroundingParams,
    static_obstacles: Sequence[StaticObstacleInput],
    goal_references: Mapping[str, tuple[float, float]] | None,
) -> list[EscortObstacleHit]:
    # The escort obstacle guard, shared by the candidate filter and the
    # post-selection backstop. Without a geometry there is no footprint to
    # sweep (`escort_obstacles` module docstring).
    if geometry is None or not static_obstacles:
        return []
    final = _dispatched_escort_parameters(
        yielder_id, yield_parameters, snapshot, geometry, params, goal_references
    )
    return escort_obstacle_hits(
        yielder_id,
        final,
        snapshot,
        geometry,
        static_obstacles,
        escort_obstacle_margin_m(geometry, params),
    )


def filter_escort_park_candidates(
    selection: RetreatSelection,
    snapshot: SnapshotFrame,
    params: GroundingParams,
    *,
    geometry: SceneGeometry | None = None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
) -> RetreatSelection:
    """Drop the retreat candidates whose escort leg would pass their park point.

    prereg-v3 A28(ii), owner ruling 2026-10-16: with
    `params.escort_park_clearance`, each candidate's escort legs are built as
    `_ground_derived` would dispatch them for that candidate (its escort and
    queued clearances, then `grounding_view.apply_escort_headings`' headings
    and turn cap) and swept against its park point
    (`escort_clearance.escort_park_violations`). A candidate with any leg
    inside `params.min_distance_m` is dropped; one with no escort leg (an
    infeasible or dropped escort) is kept for the existing checks. The
    survivors keep their rank and are re-lettered A.. in generation order,
    as `generate_retreat_candidates` letters the survivors of its own sweep,
    so stage 2 and grounding resolve one positional letter set. Every reader
    of the selection gets it through `prepare_filtered_retreat_selection`
    (prereg-v3 A29 item (i)), never by calling this on its own.

    With `params.escort_obstacle_guard` the same pass also drops a candidate
    whose escort legs (built the same way) enter a declared static obstacle
    grown by `robot.half_width_m + retreat_box_margin_m`
    (`escort_obstacles.escort_obstacle_hits`), recorded in
    `escort_obstacle_filtered`. A candidate the park check drops is not
    swept against the obstacles. Both drops share one re-lettering, so
    every label in either tag is a generation label.

    Args:
        selection: `prepare_retreat_selection`'s output.
        snapshot: The frame the selection was prepared from.
        params: Grounding parameters (the switches, `min_distance_m`,
            `retreat_box_margin_m`).
        geometry: The geometry the selection was prepared on, or None.
        goal_references: Robot id -> current task node, as handed to the
            grounder (read only by `apply_escort_headings`).
        static_obstacles: Fixed obstacles of the running scenario, read
            only by the escort obstacle guard.

    Returns:
        `selection` itself when both switches are off, it has no candidates
        or nothing is dropped; otherwise a copy with the survivors,
        `escort_park_filtered` recording each park drop as a tag and
        `escort_park_dropped` recording it structured, and
        `escort_obstacle_filtered` recording each obstacle drop.
    """
    if not (params.escort_park_clearance or params.escort_obstacle_guard):
        return selection
    if not selection.candidates:
        return selection
    order = selection.crossing_order
    survivors: list[RetreatCandidate] = []
    dropped: list[tuple[str, EscortLeg]] = []
    dropped_poses: list[tuple[float, float]] = []
    blocked: list[tuple[str, EscortObstacleHit]] = []
    for candidate in selection.candidates:
        escort, crossing_clear = _candidate_escort(
            snapshot, selection.yielder_id, order, candidate, params, geometry
        )
        if not escort.feasible:
            survivors.append(candidate)
            continue
        park_x, park_y = _park_point(candidate)
        parameters: dict[str, Any] = {
            "retreat_x_m": park_x,
            "retreat_y_m": park_y,
            "passer_robot_id": order[0],
            "passer_clear_m": escort.value_m,
            "passer_escort_distance_m": escort.value_m,
            "crossing_order": list(order),
        }
        if crossing_clear is not None:
            parameters["crossing_clear_m"] = list(crossing_clear)
            parameters["crossing_escort_m"] = list(crossing_clear)
        legs = (
            _escort_park_legs(
                selection.yielder_id, parameters, snapshot, geometry, params, goal_references
            )
            if params.escort_park_clearance
            else []
        )
        if legs:
            dropped.extend((candidate.label, leg) for leg in legs)
            dropped_poses.extend((park_x, park_y) for _ in legs)
            continue
        hits = (
            _escort_obstacle_legs(
                selection.yielder_id,
                parameters,
                snapshot,
                geometry,
                params,
                static_obstacles,
                goal_references,
            )
            if params.escort_obstacle_guard
            else []
        )
        if hits:
            blocked.extend((candidate.label, hit) for hit in hits)
        else:
            survivors.append(candidate)
    if not dropped and not blocked:
        return selection
    # The infeasibility cause is the best-ranked dropped candidate's, from
    # whichever check dropped it; with the guard off that is always the park
    # check, as before the guard existed.
    ranked = [candidate.label for candidate in selection.candidates]
    park_first = not blocked or (
        bool(dropped) and ranked.index(dropped[0][0]) < ranked.index(blocked[0][0])
    )
    update: dict[str, Any] = {"candidates": reletter_candidates(survivors)}
    if dropped:
        update |= {
            "escort_park_filtered": [
                f"{label}:{park_clearance_suffix(leg)}" for label, leg in dropped
            ],
            "escort_park_infeasible": [
                escort_hits_park_reason(leg)
                for label, leg in dropped
                if park_first and label == dropped[0][0]
            ],
            "escort_park_dropped": [
                DroppedCandidate(
                    label=label,
                    x=x,
                    y=y,
                    passer_id=leg.passer_id,
                    clearance_m=round(leg.park_clearance_m, 3),
                )
                for (label, leg), (x, y) in zip(dropped, dropped_poses, strict=True)
            ],
        }
    if blocked:
        update |= {
            "escort_obstacle_filtered": [
                f"{label}:{obstacle_hit_suffix(hit)}" for label, hit in blocked
            ],
            "escort_obstacle_infeasible": [
                escort_hits_obstacle_reason(hit)
                for label, hit in blocked
                if not park_first and label == blocked[0][0]
            ],
        }
    return selection.model_copy(update=update)


def prepare_filtered_retreat_selection(
    frame: SnapshotFrame,
    yielder_id: str,
    crossing_ids: Sequence[str],
    params: GroundingParams,
    *,
    geometry: SceneGeometry | None = None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> RetreatSelection:
    """The retreat selection every consumer reads: prepared, then escort/park filtered.

    prereg-v3 A29 item (i): dispatch (`_ground_derived`), stage 2
    (`run_retreat_stage2`), Arm B's shadow retreat, the plan verifier's
    yield->reroute model (`_derived_reroute_reason`) and the A15(iv)
    partner swap all read this one selection, so with
    `params.escort_park_clearance` none of them can name a candidate
    dispatch dropped. The unfiltered candidates survive only as provenance
    (`RetreatSelection.escort_park_filtered`). With the switch off this is
    `prepare_retreat_selection` exactly.

    Args:
        frame: Current scene snapshot.
        yielder_id: Robot that retreats (after `resolve_yield_roles`).
        crossing_ids: Robots that will cross, in passing order.
        params: Grounding parameters.
        geometry: Declared scene geometry or the grounding view's, or None.
        static_obstacles: Fixed obstacles the candidates are swept against.
        goal_references: Robot id -> current task node, as handed to the
            grounder (read only by the filter's escort headings).

    Returns:
        The selection with the survivors re-lettered A.. in rank order;
        empty candidates and a non-empty `escort_park_infeasible` when the
        filter dropped every candidate.
    """
    selection = prepare_retreat_selection(
        frame,
        yielder_id,
        crossing_ids,
        params,
        geometry=geometry,
        static_obstacles=static_obstacles,
    )
    return filter_escort_park_candidates(
        selection,
        frame,
        params,
        geometry=geometry,
        goal_references=goal_references,
        static_obstacles=static_obstacles,
    )


def _ground_derived(
    result: ReasonerResult,
    *,
    snapshot: SnapshotFrame | None,
    params: GroundingParams,
    retreat_choice: RetreatChoiceDecision | None,
    crossing_order: Sequence[str] | None,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Rev-8 Appendix A grounding: verified-or-degrade, never blind constants.

    Non-yield strategies reuse the legacy templates on the snapshot positions
    (so the reverse same-side refusal still applies). A yield runs
    `resolve_yield_roles`, then `prepare_retreat_selection` for the grounded
    yielder, then applies the stage-2 choice. An infeasible backup or escort,
    or no surviving candidate, grounds a `reroute` of the yielder instead of a
    yield (rev-8 A.2/A.3); a gate or same-side refusal keeps the gate's wait
    fan-out. Every departure from the decision is tagged in `degradations`.
    With `params.escort_park_clearance` (prereg-v3 A28(ii)), candidates
    whose escort leg would pass within `min_distance_m` of their park point
    are dropped before the stage-2 choice is resolved
    (`filter_escort_park_candidates`), and the yield is infeasible only when
    none survives; the chosen yield's leg is checked again as a backstop.
    Legs are swept with the heading and distance M4 will drive, i.e. after
    `grounding_view.apply_escort_headings` (hence `goal_references`, read
    only there).
    """
    decision = result.decision
    if decision is None or not decision.congestion_detected:
        raise CommandGroundingError("cannot ground an empty or non-congestion decision")

    missing = (
        list(decision.involved_robots)
        if snapshot is None
        else [rid for rid in decision.involved_robots if snapshot.find_robot(rid) is None]
    )
    if decision.strategy in _SPATIAL_STRATEGIES and (snapshot is None or missing):
        reason = (
            "distances unavailable: no snapshot"
            if snapshot is None
            else f"distances unavailable: {', '.join(missing)} not in snapshot"
        )
        return _nonspatial_wait(result, decision, reason, ["distances=unavailable"])

    positions = (
        None
        if snapshot is None
        else {state.robot_id: (state.x, state.y) for state in snapshot.robots}
    )
    if decision.strategy == "junction_clear" and snapshot is not None:
        # Scope (prereg-v2 build-order step 5): `junction_clear`'s composite
        # grounding is implemented for DERIVED mode only -- the shipped,
        # live `config/rag.yaml` mode and the only one IB10 is tested under.
        # LEGACY mode has no feasibility bands to stage a recede-then-yield
        # sequence against, so it is deliberately left on the generic
        # catch-all below (the same degradation every strategy this mode
        # has no specific case for already gets), consistent with how
        # legacy mode is "the pre-switch grounder, frozen" territory.
        candidates = (
            _junction_recede_candidates(decision, geometry) if geometry is not None else []
        )
        # The same predicate `groundable_strategies` offers M2 on. Without a
        # cross-axis arm `candidates` is already empty, so this is the old
        # `junction_recede_offset_m is not None` gate, verbatim in effect.
        ranked = (
            rank_recede_candidates(snapshot, candidates, geometry, params)
            if geometry is not None and junction_clear_declared(geometry)
            else []
        )
        if not ranked:
            # No recede precondition (no declared pocket, or no cross-axis
            # candidate survives chi): "v1 behavior ... single yield or
            # no-op" (M5 spec section) -- plain `yield` over every involved
            # robot; J1 (`_junction_same_axis_order`) already drops a
            # cross-axis robot to no-op there, with no recede at all.
            fallback_result = result.model_copy(
                update={"decision": _as_yield_decision(decision)}
            )
            command = _ground_derived(
                fallback_result,
                snapshot=snapshot,
                params=params,
                retreat_choice=retreat_choice,
                crossing_order=crossing_order,
                geometry=geometry,
                static_obstacles=static_obstacles,
                yield_feasibility_mode=yield_feasibility_mode,
                goal_references=goal_references,
            )
            if crossing_order is None:
                # Forcing-audit A4: an explicit caller override is the
                # operative order; only the decision's own order is discarded.
                command = _tag_discarded_order(command, decision)
            # Forcing-audit A7: MERGE onto the plain yield's own tags (e.g.
            # `retreat=default:*`, `yield=infeasible:*`,
            # `order=junction_same_axis`), never replace them -- this is the
            # path the fallback_exhausted analysis scores.
            tags = [*command.get("degradations", []), "junction_clear=fallback:no_candidates"]
            # Loudness guard (step-6 coordinator ruling): `no_candidates` also
            # fires for an unrelated, legitimate reason (no cross-axis arms
            # under a fully-declared geometry), so it is not on its own a
            # signal that a goal-table field is missing. This tag is added
            # ONLY when a field actually is, independent of why `ranked` came
            # back empty, so its absence is a clean deploy check.
            missing = _junction_geometry_missing_fields(geometry)
            if missing:
                tags.append(_shipped_unsolved_tag(missing))
            return _with_degradations(command, tags)
        plan = _ground_junction_clear_phases(
            result,
            snapshot=snapshot,
            params=params,
            geometry=geometry,  # geometry is not None: ranked is non-empty only then
            static_obstacles=static_obstacles,
            yield_feasibility_mode=yield_feasibility_mode,
            retreat_choice=retreat_choice,
            goal_references=goal_references,
        )
        # The standalone, single-command contract every other strategy keeps
        # (`ground_reasoner_result` always returns one dict): the NEXT
        # unresolved step. Flag-off (`plan_tracker is None`, no phase queue
        # to advance it) dispatches just this one phase and stops there --
        # safe (the exemption pairing is already correct for it) but not
        # fully orchestrated; flag-on, M5's phase queue
        # (`swarm_orchestrator.junction_phase_queue`) calls
        # `ground_junction_clear_phases` itself for the REST of `plan.phases`
        # and `plan.fallback_command`, seeded from this SAME decision cycle.
        return plan.phases[0].command
    if decision.strategy != "yield" or snapshot is None:
        legacy = _ground_legacy(
            result, positions, geometry, static_obstacles, yield_feasibility_mode
        )
        shortened_tags: list[str] = []
        if decision.strategy == "reverse" and snapshot is not None:
            robot_ids = resolve_robot_order(decision)
            verdict = (
                _reverse_obstacle_verdict(robot_ids, snapshot, geometry, params, static_obstacles)
                if any(action["action"] == "reverse" for action in legacy["actions"])
                else _ReverseGuardVerdict([], {})
            )
            hits = verdict.refused
            if verdict.shortened:
                legacy, shortened_tags = _shorten_reverse_legs(legacy, verdict.shortened)
                # Belt and braces: the legs actually dispatched are re-swept;
                # a hit here (never expected, the verdict swept the same legs)
                # falls back to the strict refusal.
                assert geometry is not None and params is not None
                dispatched_legs = [
                    (action["robot_id"], float(action["parameters"]["backup_distance_m"]))
                    for action in legacy["actions"]
                    if action["action"] == "reverse"
                ]
                if reverse_obstacle_hits(
                    dispatched_legs,
                    snapshot,
                    static_obstacles,
                    escort_obstacle_margin_m(geometry, params),
                ):
                    hits = [hit for hit, _ in verdict.shortened.values()]
            if hits:
                # Refused as the same-side refusal is: every involved robot
                # waits, one tag per blocked leg, no partial reverse.
                return _with_degradations(
                    {
                        "command_id": legacy["command_id"],
                        "actions": _reverse_refusal_actions(
                            robot_ids, _LEGACY_WAIT_SEC, reverse_hits_obstacle_reason(hits[0])
                        ),
                        "expected_resolution_time_sec": _LEGACY_WAIT_SEC,
                        "fallback": "stop",
                    },
                    [f"reverse=infeasible:{reverse_hits_obstacle_reason(hit)}" for hit in hits],
                )
        return _with_degradations(
            legacy,
            [
                *legacy.get("degradations", []),
                *_legacy_template_degradations(decision, legacy),
                *shortened_tags,
            ],
        )

    roles = resolve_yield_roles(
        decision,
        snapshot,
        geometry=geometry,
        static_obstacles=static_obstacles,
        yield_feasibility_mode=yield_feasibility_mode,
        crossing_order=crossing_order,
        params=params,
        goal_references=goal_references,
    )
    degradations = list(roles.degradations)
    if roles.refusal_reason is not None:
        return _wait_fan_out(result, roles.robot_ids, roles.refusal_reason, degradations)

    selection = prepare_filtered_retreat_selection(
        snapshot,
        roles.yielder_id,
        roles.crossing_order,
        params,
        geometry=geometry,
        static_obstacles=static_obstacles,
        goal_references=goal_references,
    )
    if not selection.backup.feasible:
        degradations.append(f"yield=infeasible:{selection.backup.reason}")
        return _reroute_yielder(result, decision, roles, degradations)
    if (
        not selection.candidates
        and not selection.escort_park_filtered
        and not selection.escort_obstacle_filtered
    ):
        degradations.append("retreat=no-valid-candidate")
        return _reroute_yielder(result, decision, roles, degradations)
    if selection.deepened_from_m is not None:
        degradations.append(
            f"retreat=deepened:{selection.deepened_from_m:g}->{selection.backup.value_m:g}"
        )
    degradations.extend(
        f"{_ESCORT_PARK_FILTERED_TAG}:{entry}" for entry in selection.escort_park_filtered
    )
    degradations.extend(
        f"{_ESCORT_OBSTACLE_FILTERED_TAG}:{entry}" for entry in selection.escort_obstacle_filtered
    )
    if not selection.candidates:
        degradations.extend(
            f"yield=infeasible:{reason}" for reason in selection.escort_park_infeasible
        )
        degradations.extend(
            f"yield=infeasible:{reason}" for reason in selection.escort_obstacle_infeasible
        )
        return _reroute_yielder(result, decision, roles, degradations)

    chosen = selection.candidates[0]
    if retreat_choice is None:
        degradations.append("retreat=default:no_choice")
    else:
        match = next(
            (c for c in selection.candidates if c.label == retreat_choice.retreat_choice),
            None,
        )
        if match is None:
            degradations.append("retreat=default:invalid_label")
        else:
            chosen = match

    passer_id = roles.crossing_order[0]
    escort, crossing_clear = _candidate_escort(
        snapshot, roles.yielder_id, roles.crossing_order, chosen, params, geometry
    )
    if not escort.feasible:
        degradations.append(f"yield=infeasible:{escort.reason}")
        return _reroute_yielder(result, decision, roles, degradations)

    hold_sec = params.hold_backstop_sec
    wait_sec = params.wait_backstop_sec
    resolution_sec = params.resolution_backstop_sec
    if crossing_clear is not None:
        # Backstops scaled by the passers' budget, as the legacy multi-passer
        # yield does.
        budget = _passer_budget(crossing_clear)
        hold_sec = round(hold_sec * budget, 1)
        wait_sec = round(wait_sec * budget, 1)
        resolution_sec = round(resolution_sec * budget, 1)
    yield_parameters: dict[str, Any] = {
        "backup_distance_m": chosen.backup_m,
        "hold_sec": hold_sec,
        "pull_off_lateral_m": chosen.lateral_m,
        "retreat_choice": chosen.label,
        "retreat_x_m": _park_point(chosen)[0],
        "retreat_y_m": _park_point(chosen)[1],
        "reason": decision.root_cause,
        "passer_robot_id": passer_id,
        "passer_clear_m": escort.value_m,
        "passer_escort_distance_m": escort.value_m,
        "crossing_order": list(roles.crossing_order),
    }
    if crossing_clear is not None:
        yield_parameters["crossing_clear_m"] = list(crossing_clear)
        yield_parameters["crossing_escort_m"] = list(crossing_clear)
    # prereg-v3 A25: under the dynamic switch M4 holds the backup line; hand
    # it the line the candidates were swept along, not the yielder's heading.
    facing = (
        backup_line_facing(snapshot, roles.yielder_id, passer_id, geometry)
        if params.dynamic_scene_arms
        else None
    )
    if facing is not None:
        yield_parameters["backup_facing_rad"] = round(facing[0], 6)
        yield_parameters["backup_reference_yaw_rad"] = round(facing[1], 6)
    if roles.grounded_from is not None:
        yield_parameters["yield_robot_grounded_from"] = roles.grounded_from
        yield_parameters["yield_regrounded_reason"] = roles.regrounded_reason
    if params.escort_park_clearance:
        # Backstop: the chosen candidate survived the filter on the same leg.
        hits = _escort_park_legs(
            roles.yielder_id, yield_parameters, snapshot, geometry, params, goal_references
        )
        if hits:
            degradations.extend(f"yield=infeasible:{escort_hits_park_reason(leg)}" for leg in hits)
            return _reroute_yielder(result, decision, roles, degradations)
    if params.escort_obstacle_guard:
        # Backstop, as for the park point: the chosen candidate survived the
        # filter on the same leg.
        blocked = _escort_obstacle_legs(
            roles.yielder_id,
            yield_parameters,
            snapshot,
            geometry,
            params,
            static_obstacles,
            goal_references,
        )
        if blocked:
            degradations.extend(
                f"yield=infeasible:{escort_hits_obstacle_reason(hit)}" for hit in blocked
            )
            return _reroute_yielder(result, decision, roles, degradations)
    backout_hit = _yield_backout_obstacle_hit(
        snapshot,
        roles.yielder_id,
        passer_id,
        chosen.backup_m,
        geometry,
        params,
        static_obstacles,
    )
    if backout_hit is not None:
        # Refused as the feasibility gate refuses: every robot of the yield
        # waits, no partial yield.
        degradations.append(f"yield=infeasible:{backout_hits_obstacle_reason(backout_hit)}")
        return _wait_fan_out(
            result, roles.robot_ids, _yield_backout_refusal_reason(backout_hit), degradations
        )
    actions: list[dict[str, Any]] = [
        {"robot_id": roles.yielder_id, "action": "yield", "parameters": yield_parameters}
    ]
    for position, robot_id in enumerate(roles.crossing_order):
        actions.append(
            {
                "robot_id": robot_id,
                "action": "temporary_wait",
                "parameters": {
                    "duration_sec": wait_sec,
                    "linked_position": position,
                },
            }
        )
    # Off-lane involved robots hold like the passers, unlinked: M4 releases
    # every wait under the command when the yield terminates. The
    # `requested_strategy` marks a wait substituted for the decided strategy
    # (as the refusal fan-outs do), so `project_dispatched_legs` reads it as
    # a `wait`, not a `cross`.
    actions.extend(
        {
            "robot_id": robot_id,
            "action": "temporary_wait",
            "parameters": {
                "duration_sec": wait_sec,
                "requested_strategy": "yield",
                "reason": "outside the yield's lane conflict",
            },
        }
        for robot_id in roles.off_lane
    )
    return validate_coordination_command(
        {
            "command_id": f"{result.request_id}-yield",
            "actions": actions,
            "expected_resolution_time_sec": resolution_sec,
            "fallback": "stop",
            "degradations": degradations,
        }
    )


class JunctionClearPhase(BaseModel):
    """One dispatched command of a `junction_clear` resolution's sequence."""

    model_config = ConfigDict(frozen=True)

    label: Literal["recede", "cross", "release"]
    # The receding robot, for a "recede" phase; None for the final "cross"
    # (yield-axis) phase and for the trailing "release" phase (freeze-
    # blocking finding 2, step-7a fix: no new maneuver is commanded here,
    # only a staggered hold).
    robot_id: str | None
    command: dict[str, Any]
    # Every robot `command` addresses only to hold it (`temporary_wait`),
    # not to execute a leg of the ACCEPTED plan in this phase. M5 must
    # never route one of these robots' status from THIS command onto the
    # tracked plan's leg for it: that leg's real action (e.g. robot_1's
    # eventual `yield`) is still `pending`, dispatched by a LATER phase --
    # routing this phase's hold-`COMPLETED` onto it would mark it `done`
    # before it ever ran. Disjoint from the command's acting robot(s).
    held_robot_ids: tuple[str, ...] = ()


class JunctionClearPhasePlan(BaseModel):
    """The full ordered phase sequence M3 grounds for one `junction_clear` decision.

    Computed entirely from the ONE snapshot the triggering decision was made
    on: the scene does not change while an earlier phase's command is in
    flight (no other M2 analysis runs mid-sequence, and the robots not yet
    dispatched in the current phase are held by it, `temporary_wait`), so
    every later phase's geometry is valid when computed up front, not only
    when M5 is about to dispatch it. M5's phase queue
    (`swarm_orchestrator.junction_phase_queue`) owns dispatching `phases` in
    order and substituting `fallback_command` for the remaining robots on a
    FAILED recede, never re-deriving this plan or re-invoking M2.

    Freeze-blocking finding 2 (2026-10-02 IB10 composite smoke, episode 2):
    with 2+ recede candidates, `phases` carries one trailing `"release"`
    phase after `"cross"`. Without it, every recede candidate's hold
    (`held_robot_ids` in the cross phase) lapses together the instant
    `cross` resolves, so M4's per-robot base-mission resume (`BaseMissionDriver.
    on_status`, keyed on that SHARED command's terminal status) releases
    them all back toward their own base-mission goals at once -- a fresh,
    unordered encounter on the SAME N-S line the composite just cleared
    (both recede pockets sit on one axis coordinate, so there is no lateral
    room to pass). The `"release"` phase holds every recede candidate but
    the chi-cheapest one (`ranked[0]`, the first to recede under the default
    `plan_dispatch_order_source: chi`; under R3.3's `model_when_verified` it
    is still the release lead, whatever the recede order was) PLUS the
    grounded yielder (`"the yielder re-enters last"`, (a) Sequencing) via a
    plain `yield` action whose `passer_robot_id` is `ranked[0]` -- reusing
    M4's existing odometry-gated `CrossingChain` (`swarm_execution.
    crossing_chain`) UNCHANGED, never a new M4 mechanism or a fixed timer
    (which would reproduce the exact bug: two identical fixed waits release
    together regardless of real clearance). `ranked[0]` itself is addressed
    by NO command in this phase, so nothing re-suppresses it: it resumes
    immediately, exactly like any other robot whose last owning command
    resolved with none to follow. Scoped to exactly ONE release stage (lead
    goes first, every other held robot follows together once the lead
    clears) -- correct for IB10's 2-candidate case; a 3+-candidate scene
    would need a full N-way chain, not built here (out of this task's
    scope).
    """

    model_config = ConfigDict(frozen=True)

    phases: list[JunctionClearPhase] = Field(min_length=1)
    # Plain `yield` over every involved robot (`_as_yield_decision` with no
    # restriction) -- "v1 behavior ... single yield or no-op" exactly, per
    # the M5 spec section. Dispatched by M5 in place of whichever phase
    # resolves FAILED, for every robot that phase (and every one after it)
    # would have addressed. Also holds every recede candidate that may
    # already have receded by the time of a later failure
    # (`fallback_held_robot_ids`): J1 drops them from the plain yield's own
    # order, but a ALREADY-receded one's base mission must still not be
    # free to resume through the junction while the fallback yield runs.
    fallback_command: dict[str, Any]
    fallback_held_robot_ids: tuple[str, ...] = ()


def ground_junction_clear_phases(
    result: ReasonerResult,
    *,
    snapshot: SnapshotFrame,
    params: GroundingParams,
    geometry: SceneGeometry,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    yield_feasibility_mode: YieldFeasibilityMode = "off",
    retreat_choice: RetreatChoiceDecision | None = None,
    recede_order: Sequence[str] | None = None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> JunctionClearPhasePlan:
    """Ground a `junction_clear` decision's full recede-then-yield dispatch sequence.

    One command per phase, each independently schema-valid and
    dispatchable: a `reverse` command per recede candidate, in chi order
    (`maneuver_geometry.rank_recede_candidates` -- "Single yielder by
    default; a two-robot recede ... is a staggered sequential fallback,
    never simultaneous" is this same ascending order, one phase per
    candidate, never two in the same command), then the ordinary single
    `yield` command for the yield-axis robots (`_ground_derived`'s own yield
    branch, reused verbatim via `_as_yield_decision`, never a second
    implementation).

    `recede_order` (prereg-v3 R3.3, `plan_dispatch_order_source:
    model_when_verified`) replaces ONLY the order the recede phases are
    emitted in -- the caller passes the model's own verified recede order.
    Everything else stays keyed to chi rank, deliberately: each candidate's
    pocket is still `recede_pocket_offset_m(geometry, <its chi rank>)`, and
    the cross phase's holds, the release phase (lead = chi rank 0, its
    `crossing_order`/`crossing_clear_m`) and the fallback's holds are
    unchanged. Pockets follow chi rank, not dispatch order, because the
    release geometry is built on them: the release lead must sit at the
    rank-0 (deepest) pocket and `passer_clear_m`/`receder_clears` are sized
    from the rank-indexed pockets, so moving pockets with dispatch order
    would park a non-lead at the deep pocket while its clearance is sized
    from the shallow one. With chi-rank pockets the post-recede configuration
    is identical to the chi-ordered dispatch; only the temporal order of the
    recede legs differs (each recede is a straight reverse along the
    robot's own arm to a scene-constant pocket, measured on the decision's
    one snapshot with every other robot held, so its distance does not
    depend on which recede ran first). The one ordering that IS physical --
    two candidates stacked on the SAME arm, where the outer one must recede
    first -- is excluded upstream, not here: chi charges
    `junction_recede_cost_follower_weight` (0.5) per follower, above
    `junction_recede_order_epsilon` (0.15), so such an inversion never
    verifies `vlm_verbatim` and never reaches this argument.

    Every phase's command addresses EVERY involved robot: the active one
    with its real maneuver, every other one with `temporary_wait`. This is
    load-bearing for safety, not cosmetic: `safety.admitted_partners` exempts
    a `reverse` only against the OTHER members of its OWN command (the (a)
    Safety section's citation), and the recede legs start 0.24-0.34 m from
    the yield-axis pair -- a single-robot command would latch immediately,
    before the recede could even begin. The held robots also stay
    `temporary_wait`-ed through the FINAL phase: `reverse` never holds (M4's
    command bus always resolves it with `hold_sec=0.0`), so without this a
    receded robot's base mission could resume toward its original goal, back
    through the junction, while the yield-axis pair is still crossing.

    The decision first passes through the grounding view
    (`reasoning.rag.grounding_view.resolve_grounding_view`): a declared
    parked robot (`geometry.parked_robots`) M2 named is dropped from the
    recede set, the yield-axis set, every crossing order and every hold,
    and each returned command (every phase and the fallback) carries its
    `grounding=parked_excluded:<id>` tag. Dynamic arms never apply here
    (`junction_clear` is declared-geometry only).

    Args:
        result: Validated M2 reasoner output, strategy `junction_clear`.
        snapshot: The scene frame every phase is grounded from (see
            `JunctionClearPhasePlan`'s docstring).
        params: Grounding parameters: the chi weights and recede hold
            (`junction_recede_cost_*`, `junction_recede_hold_sec`), and the
            ordinary yield bands/clearances the final phase uses.
        geometry: Declared scene geometry; must declare `arms` and
            `junction_recede_offset_m` for a non-degenerate plan -- the
            caller (`_ground_derived`'s `junction_clear` branch) is
            responsible for falling back to plain `yield` first when it does
            not, or when no candidate survives chi ranking; this function
            does not degrade on its own.
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode for the final
            (yield-axis) phase.
        retreat_choice: Derived-mode stage-2 answer for the final phase, if
            any; never meaningful for a recede phase (no stage 2 exists for
            a straight-line recede to a declared pocket).
        recede_order: The order to emit the recede phases in, or None (the
            default) for chi order -- byte-identical to before this argument
            existed. Must be a permutation of the chi-ranked candidates.
        goal_references: Robot id -> current task node (M5's registry), read
            only under `params.dynamic_scene_arms` to give each escorted
            passer (cross phase, fallback) its goal-bearing heading
            (`grounding_view.apply_escort_headings`); None uses the
            snapshot's goals. Under the same switch every phase's
            yield/reverse backup — each recede into its pocket included — is
            marked `backup_line_hold` (`grounding_view.apply_backup_line_hold`).

    Returns:
        The full phase sequence plus the plain-`yield` fallback command.
        Every returned command's `degradations` carries
        `junction_geometry=shipped_unsolved:missing=junction_backup_clearance_m`
        when `geometry` declares `junction_recede_offset_m` (required to
        reach this function at all) without also declaring
        `junction_backup_clearance_m` (J2): the cross phase and fallback
        still ground, but through the shipped 1.7 m head-on clearance
        rather than the study's junction-scoped number
        (loudness guard, step-6 coordinator ruling; never changes which
        numbers are grounded, only tags the command).

    Raises:
        CommandGroundingError: If the decision is empty, not
            `congestion_detected`, not `junction_clear`, or no recede
            candidate survives chi ranking under `geometry` (the caller's
            job to check first).
        ValueError: If `recede_order` is not a permutation of the
            chi-ranked recede candidates.
    """
    view: GroundingView | None = None
    if result.decision is not None and result.decision.congestion_detected:
        view = resolve_grounding_view(result.decision, snapshot, geometry, params)
        result = result.model_copy(update={"decision": view.decision})
    plan = _ground_junction_clear_phases(
        result,
        snapshot=snapshot,
        params=params,
        geometry=geometry,
        static_obstacles=static_obstacles,
        yield_feasibility_mode=yield_feasibility_mode,
        retreat_choice=retreat_choice,
        recede_order=recede_order,
        goal_references=goal_references,
    )
    if view is not None and view.tags:
        plan = _tag_phase_plan(plan, view.tags)
    return _escort_phase_plan(plan, snapshot, geometry, params, goal_references)


def _escort_phase_plan(
    plan: JunctionClearPhasePlan,
    snapshot: SnapshotFrame,
    geometry: SceneGeometry,
    params: GroundingParams,
    goal_references: Mapping[str, tuple[float, float]] | None,
) -> JunctionClearPhasePlan:
    if not params.dynamic_scene_arms:
        return plan

    def escorted(command: dict[str, Any]) -> dict[str, Any]:
        command = apply_escort_headings(command, snapshot, geometry, params, goal_references)
        return apply_backup_line_hold(command, params)

    phases = [
        phase.model_copy(update={"command": escorted(phase.command)}) for phase in plan.phases
    ]
    return plan.model_copy(
        update={"phases": phases, "fallback_command": escorted(plan.fallback_command)}
    )


def _tag_phase_plan(plan: JunctionClearPhasePlan, tags: Sequence[str]) -> JunctionClearPhasePlan:
    # Every dispatched command of the sequence carries the view's provenance,
    # so whichever phase (or the fallback) runs, its artifact shows it.
    def tagged(command: dict[str, Any]) -> dict[str, Any]:
        return _with_degradations(command, [*command.get("degradations", []), *tags])

    phases = [phase.model_copy(update={"command": tagged(phase.command)}) for phase in plan.phases]
    return plan.model_copy(
        update={"phases": phases, "fallback_command": tagged(plan.fallback_command)}
    )


def _ground_junction_clear_phases(
    result: ReasonerResult,
    *,
    snapshot: SnapshotFrame,
    params: GroundingParams,
    geometry: SceneGeometry,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    yield_feasibility_mode: YieldFeasibilityMode = "off",
    retreat_choice: RetreatChoiceDecision | None = None,
    recede_order: Sequence[str] | None = None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> JunctionClearPhasePlan:
    """`ground_junction_clear_phases` on an already-resolved grounding view.

    The internal entry point: `_ground_derived`'s `junction_clear` branch
    calls it with the decision `ground_reasoner_result` already passed
    through `resolve_grounding_view`, so the view is never resolved twice.
    `goal_references` reaches the yield phases' escort/park filter (A29
    item (i)), so they filter with the goals the default plan does.
    """
    decision = result.decision
    if decision is None or not decision.congestion_detected:
        raise CommandGroundingError("cannot ground an empty or non-congestion decision")
    if decision.strategy != "junction_clear":
        raise CommandGroundingError(
            "ground_junction_clear_phases needs a junction_clear decision, got "
            f"{decision.strategy!r}"
        )
    candidates = _junction_recede_candidates(decision, geometry)
    ranked = rank_recede_candidates(snapshot, candidates, geometry, params)
    if not ranked:
        raise CommandGroundingError(
            "junction_clear: no recede candidate survives chi ranking under this geometry"
        )
    # Loudness guard (step-6 coordinator ruling): a pocket is declared
    # (`junction_recede_offset_m`, or `ranked` would be empty above) but J2's
    # junction-scoped clearance may not be -- the cross phase below then
    # grounds through `_ground_derived`'s ordinary yield branch, which falls
    # back to the shipped 1.7 m head-on clearance with no error (bug 4,
    # `docs/implementation_notes.md` 2026-10-02 step-5 post-landing entry).
    # Never behavior-changing: every phase still grounds exactly the numbers
    # it would have without this guard, only the tag is added. `missing` is
    # always `[]` or exactly `["junction_backup_clearance_m"]` here --
    # `junction_recede_offset_m` is guaranteed present, or `ranked` above
    # would already be empty.
    missing = _junction_geometry_missing_fields(geometry)
    missing_j2 = bool(missing)

    fallback_result = result.model_copy(update={"decision": _as_yield_decision(decision)})
    fallback_command = _tag_discarded_order(
        _ground_derived(
            fallback_result,
            snapshot=snapshot,
            params=params,
            retreat_choice=None,
            crossing_order=None,
            geometry=geometry,
            static_obstacles=static_obstacles,
            yield_feasibility_mode=yield_feasibility_mode,
            goal_references=goal_references,
        ),
        decision,
    )
    # Hold every recede candidate the fallback's own plain-yield grounding
    # does not already address (J1 drops them from its order on purpose):
    # one of them may already have receded by the time of a later failure,
    # and its base mission must not be free to resume through the junction
    # while this fallback yield runs.
    fallback_addressed = {action["robot_id"] for action in fallback_command["actions"]}
    fallback_extra_holds = [
        {
            "robot_id": robot_id,
            "action": "temporary_wait",
            "parameters": {"duration_sec": params.wait_backstop_sec},
        }
        for robot_id in ranked
        if robot_id not in fallback_addressed
    ]
    if fallback_extra_holds:
        fallback_command = validate_coordination_command(
            {**fallback_command, "actions": [*fallback_command["actions"], *fallback_extra_holds]}
        )
    if missing_j2:
        fallback_command = _with_degradations(
            fallback_command,
            [*fallback_command.get("degradations", []), _shipped_unsolved_tag(missing)],
        )

    chi_rank = {robot_id: rank for rank, robot_id in enumerate(ranked)}
    if recede_order is None:
        dispatch_order = ranked
    else:
        dispatch_order = list(recede_order)
        if sorted(dispatch_order) != sorted(ranked) or len(set(dispatch_order)) != len(ranked):
            raise ValueError(
                f"recede_order {dispatch_order!r} is not a permutation of the chi-ranked "
                f"recede candidates {ranked!r}"
            )
    phases: list[JunctionClearPhase] = []
    for robot_id in dispatch_order:
        # Step-7b ruling (iv): the pocket is assigned by chi rank AFTER
        # ranking (chi itself measures the unstaggered offset), so a declared
        # stagger moves only the non-lead candidates' pockets inward. Chi
        # rank, never dispatch position, even under `recede_order` (R3.3):
        # the release phase below is sized from these rank-indexed pockets.
        distance = recede_distance_m(
            snapshot,
            robot_id,
            geometry,
            offset_m=recede_pocket_offset_m(geometry, chi_rank[robot_id]),
        )
        assert distance is not None  # guaranteed by `rank_recede_candidates`
        actions: list[dict[str, Any]] = [
            {
                "robot_id": robot_id,
                "action": "reverse",
                "parameters": {"backup_distance_m": distance, "reason": decision.root_cause},
            }
        ]
        held_robot_ids: list[str] = []
        for other_id in decision.involved_robots:
            if other_id == robot_id:
                continue
            actions.append(
                {
                    "robot_id": other_id,
                    "action": "temporary_wait",
                    "parameters": {"duration_sec": params.junction_recede_hold_sec},
                }
            )
            held_robot_ids.append(other_id)
        recede_degradations = ["junction_clear=recede"]
        if missing_j2:
            recede_degradations.append(_shipped_unsolved_tag(missing))
        command = validate_coordination_command(
            {
                "command_id": f"{result.request_id}-junction-recede-{robot_id}",
                "actions": actions,
                "expected_resolution_time_sec": params.junction_recede_hold_sec,
                "fallback": "stop",
                "degradations": recede_degradations,
            }
        )
        phases.append(
            JunctionClearPhase(
                label="recede",
                robot_id=robot_id,
                command=command,
                held_robot_ids=tuple(held_robot_ids),
            )
        )

    yield_robots = _junction_yield_axis_robots(decision, geometry)
    yield_result = result.model_copy(
        update={"decision": _as_yield_decision(decision, yield_robots)}
    )
    yield_command = _tag_discarded_order(
        _ground_derived(
            yield_result,
            snapshot=snapshot,
            params=params,
            retreat_choice=retreat_choice,
            crossing_order=None,
            geometry=geometry,
            static_obstacles=static_obstacles,
            yield_feasibility_mode=yield_feasibility_mode,
            goal_references=goal_references,
        ),
        decision,
    )
    acting_robot_ids = {action["robot_id"] for action in yield_command["actions"]}
    extra_holds = [
        {
            "robot_id": robot_id,
            "action": "temporary_wait",
            "parameters": {"duration_sec": params.wait_backstop_sec},
        }
        for robot_id in ranked
        if robot_id not in acting_robot_ids
    ]
    cross_degradations = [*yield_command.get("degradations", []), "junction_clear=cross"]
    if missing_j2:
        # This is the actual silent-failure site: with no J2 override, this
        # yield branch falls back to the shipped 1.7 m head-on clearance
        # instead of the study's junction-scoped number, parking an N-S
        # yielder outside the tracked band with no error otherwise.
        cross_degradations.append(_shipped_unsolved_tag(missing))
    yield_command = validate_coordination_command(
        {
            **yield_command,
            "command_id": f"{result.request_id}-junction-cross",
            "actions": [*yield_command["actions"], *extra_holds],
            "degradations": cross_degradations,
        }
    )
    # Every recede candidate is held (never acting) in the cross phase,
    # whether or not its own hold needed `extra_holds` above (it may
    # already be a `temporary_wait`/absent-but-filtered member of
    # `yield_command` for an unrelated reason -- `ranked` is still the
    # correct, complete held set for THIS phase either way).
    phases.append(
        JunctionClearPhase(
            label="cross", robot_id=None, command=yield_command, held_robot_ids=tuple(ranked)
        )
    )

    if len(ranked) >= 2:
        # Freeze-blocking finding 2 (step-7a fix): stagger the post-composite
        # release instead of letting every recede candidate's hold lapse
        # together the moment the cross phase resolves (`JunctionClearPhasePlan`'s
        # docstring has the full mechanism). `ranked[0]` (chi-cheapest; the
        # first to recede unless R3.3 dispatched the model's order, the release
        # lead either way) is addressed by NO action here, so it is
        # free to resume the instant this phase is reached; every other
        # recede candidate, PLUS the grounded yielder ("the yielder re-enters
        # last", (a) Sequencing), is held via a plain `yield` action naming
        # `ranked[0]` as `passer_robot_id` -- M4's existing `CrossingChain`
        # (single-passer path, unchanged) ends each hold once `ranked[0]`'s
        # own odometry shows it cleared `passer_clear_m`, never on a fixed
        # timer. The clearance is geometry-derived, not a constant: the lead's
        # pocket offset plus the SECOND candidate's (far enough to have
        # passed the second candidate's own pocket on the same axis -- there
        # is no lateral room to pass it closer) plus `params.min_distance_m` (the
        # same safety-latch magnitude M4's own monitor enforces, redeclared
        # here rather than imported, since M3 must not depend on M4 config).
        lead_id = ranked[0]
        yielder_id = next(
            (
                action["robot_id"]
                for action in yield_command["actions"]
                if action["action"] == "yield"
            ),
            None,
        )
        release_held = [*ranked[1:], *([yielder_id] if yielder_id is not None else [])]
        # Step-7b ruling (iv): with staggered pockets the lead travels from
        # its own pocket past the SECOND candidate's (shallower) pocket, so
        # the two offsets are summed; without a stagger this is exactly the
        # original `2 * junction_recede_offset_m + min_distance_m`.
        lead_pocket_m = recede_pocket_offset_m(geometry, 0)
        second_pocket_m = recede_pocket_offset_m(geometry, 1)
        assert lead_pocket_m is not None and second_pocket_m is not None
        passer_clear_m = round(lead_pocket_m + second_pocket_m + params.min_distance_m, 3)
        def _passive_hold(hold_sec: float) -> dict[str, Any]:
            # A PASSIVE hold, not a maneuver: `command_bus_node`'s `yield`
            # branch always runs `Nav2Adapter.backup` first
            # (`backup_distance_m` defaults to 0.3 m when absent -- these
            # robots are already correctly parked, so an unrequested 0.3 m
            # additional backup would itself be a bug, not a hold). 0.0
            # completes that step on its first odometry tick, with no real
            # motion. `hold_sec` must be positive or the hold/CrossingChain
            # logic is skipped entirely (`_on_backup_result`'s
            # `hold_sec <= 0.0` branch).
            return {
                "backup_distance_m": 0.0,
                "hold_sec": hold_sec,
                "passer_robot_id": lead_id,
                "passer_clear_m": passer_clear_m,
            }

        # prereg-v3 addendum A8 (i), off unless the scene declares
        # `junction_release_pull_off_m`: every held receder on the lead's
        # lane sidesteps off it (M4's raw-cmd_vel `sidestep`) before its hold
        # starts. That delays the hold, and with it the moment M4's
        # CrossingChain takes the lead's odometry reference; the lead,
        # addressed by no action here, is already driving by then and would
        # never cover `passer_clear_m` from that late reference (2.95 m of
        # total travel, ~1.4 m of it during a ~10 s sidestep). So the
        # receder's yield also asks M4 to take that reference at dispatch,
        # keeping `passer_clear_m` measured from the lead's pocket.
        pull_offs = {
            robot_id: release_pull_off_lateral_m(geometry, robot_id, lead_id)
            for robot_id in ranked[1:]
        }

        def _receder_hold(robot_id: str) -> dict[str, Any]:
            hold = _passive_hold(params.junction_recede_hold_sec)
            pull_off = pull_offs[robot_id]
            if pull_off is None:
                return hold
            return {**hold, "pull_off_lateral_m": pull_off, "passer_reference_at_dispatch": True}

        # Every non-lead receder: a passive hold gated on the lead alone, as
        # in step 7a. Its own `yield` naming the lead is also what exempts
        # the receder/lead pair while the lead squeezes past it in the aisle
        # (`safety.admitted_partners`; the step-7b rerun measured 0.34 m).
        release_actions = [
            {
                "robot_id": robot_id,
                "action": "yield",
                "parameters": _receder_hold(robot_id),
            }
            for robot_id in ranked[1:]
        ]
        expected_resolution_sec = params.junction_recede_hold_sec
        if yielder_id is not None:
            # Step-7b ruling (vi): the yielder re-enters LAST, behind every
            # receder, through M4's ordered multi-passer path
            # (`crossing_chain.plan_crossing`): passers [lead, *receders],
            # each admitted once its predecessor clears, the hold ending only
            # when the last receder has cleared. Step 7a gated the yielder on
            # the lead alone, so it and the second receder were released at
            # the same instant onto crossing paths (rerun
            # fc_run_20261003_022532: permanent 0.416 m latch). A receder
            # clears once it has crossed the junction box: its pocket offset
            # plus the box half-length plus `min_distance_m`. The second
            # receder keeps its own lead-gated `yield` above instead of the
            # linked `temporary_wait` the ruling's text names: a
            # `temporary_wait` is not a clearing action, so the receder/lead
            # pair would lose its exemption mid-pass and latch (M4 unchanged).
            # The yielder's backstop is twice the receders' so that even a
            # timer-ended hold never frees it together with them.
            receder_pockets = [recede_pocket_offset_m(geometry, r) for r in range(1, len(ranked))]
            receder_clears = [
                round(pocket + geometry.corridor.half_length_m + params.min_distance_m, 3)
                for pocket in receder_pockets
                if pocket is not None
            ]
            assert len(receder_clears) == len(ranked) - 1
            # A pulled-off receder starts its crossing `pull_off` off the
            # axis and may steer back onto it, so its straight-line odometry
            # displacement can reach the along-axis clearance early by up to
            # that lateral leg: size the gate as the hypotenuse so the
            # along-axis progress is never less than before.
            receder_clears = [
                clear if pull_offs[robot_id] is None
                else round(math.hypot(clear, pull_offs[robot_id]), 3)
                for robot_id, clear in zip(ranked[1:], receder_clears, strict=True)
            ]
            expected_resolution_sec = 2.0 * params.junction_recede_hold_sec
            release_actions.append(
                {
                    "robot_id": yielder_id,
                    "action": "yield",
                    "parameters": {
                        **_passive_hold(expected_resolution_sec),
                        "crossing_order": [lead_id, *ranked[1:]],
                        "crossing_clear_m": [passer_clear_m, *receder_clears],
                    },
                }
            )
        release_command = validate_coordination_command(
            {
                "command_id": f"{result.request_id}-junction-release",
                "actions": release_actions,
                "expected_resolution_time_sec": expected_resolution_sec,
                "fallback": "stop",
                "degradations": ["junction_clear=release"],
            }
        )
        phases.append(
            JunctionClearPhase(
                label="release",
                robot_id=None,
                command=release_command,
                held_robot_ids=tuple(release_held),
            )
        )

    return JunctionClearPhasePlan(
        phases=phases, fallback_command=fallback_command, fallback_held_robot_ids=tuple(ranked)
    )


def _legacy_template_degradations(
    decision: CongestionDecision, command: dict[str, Any]
) -> list[str]:
    # The legacy templates mark every wait they substitute for the decided
    # strategy with `requested_strategy`; surface those as tags too.
    substituted = [
        action["parameters"]
        for action in command["actions"]
        if action["action"] == "temporary_wait"
        and action.get("parameters", {}).get("requested_strategy") == decision.strategy
    ]
    if not substituted:
        return []
    if decision.strategy == "reverse":
        return [f"reverse=infeasible:{substituted[0]['reason']}"]
    return [f"strategy=unsupported:{decision.strategy}"]


def _with_degradations(command: dict[str, Any], degradations: list[str]) -> dict[str, Any]:
    return validate_coordination_command({**command, "degradations": degradations})


def _wait_fan_out(
    result: ReasonerResult, robot_ids: list[str], reason: str, degradations: list[str]
) -> dict[str, Any]:
    # Same shape as the legacy refused-yield fan-out.
    decision = result.decision
    assert decision is not None
    return _with_degradations(
        {
            "command_id": f"{result.request_id}-{decision.strategy}",
            "actions": [
                {
                    "robot_id": robot_id,
                    "action": "temporary_wait",
                    "parameters": {
                        "duration_sec": _NONSPATIAL_WAIT_SEC,
                        "requested_strategy": decision.strategy,
                        "reason": reason,
                    },
                }
                for robot_id in robot_ids
            ],
            "expected_resolution_time_sec": _NONSPATIAL_WAIT_SEC,
            "fallback": "stop",
        },
        degradations,
    )


def _nonspatial_wait(
    result: ReasonerResult,
    decision: CongestionDecision,
    reason: str,
    degradations: list[str],
) -> dict[str, Any]:
    robot_ids = resolve_robot_order(decision)
    return _wait_fan_out(result, robot_ids, reason, degradations)


def _reroute_yielder(
    result: ReasonerResult,
    decision: CongestionDecision,
    roles: YieldRoles,
    degradations: list[str],
) -> dict[str, Any]:
    # The yield is not executable with this geometry (rev-8 A.2/A.3): the robot
    # chosen to give way reroutes instead, the others wait, and M5 reanalyzes.
    reroute = decision.model_copy(
        update={
            "strategy": "reroute",
            "involved_robots": [roles.yielder_id, *roles.crossing_order, *roles.off_lane],
        }
    )
    legacy = _ground_legacy(result.model_copy(update={"decision": reroute}), None, None, (), "off")
    return _with_degradations(legacy, degradations)


# (a0) Universal `proposed_plan` channel: M3 verify/repair engine.
#
# Division of labor (prereg-v2 design, "The VLM Coordinator"): the VLM
# proposes a scene-wide `CongestionDecision.proposed_plan`; this engine
# verifies it leg-by-leg against the SAME grounding checks the legacy/derived
# templates above already use (`_apply_yield_feasibility`'s room check via
# `yield_feasible`, `_beyond_corridor_same_side`, `_first_passer_refusal`,
# `_junction_same_axis_order`), repairs it with the fewest edits when some
# legs are infeasible, and falls back to its own derived plan
# (`_derive_default_plan`, built from `resolve_strategy_alias` /
# `resolve_yield_roles` / `resolve_robot_order` -- never a re-implementation)
# whenever the VLM's plan is absent, names an unknown robot, is inconsistent
# with the decided strategy, or needs more edits than the registered bound.
#
# This module does not change `ground_reasoner_result` or any dispatch path:
# it is a standalone audit that the next build-order step (M5 plan tracking,
# `junction_clear`) wires into execution.

PlanProvenance = Literal["vlm_verbatim", "repaired", "m3_default"]

# Why `VerifiedPlan.provenance == "m3_default"`, for callers (notably
# `reasoning.rag.plan_metrics`) that must tell "no plan to score" (`absent`,
# `unknown_robot`, `inconsistent` -- the VLM's plan never reached feasibility
# auditing) apart from "a plan was emitted but could not be feasibly repaired"
# (`repair_bound_exceeded`), without parsing `rejection_reason` text.
PlanRejectionStage = Literal["absent", "unknown_robot", "inconsistent", "repair_bound_exceeded"]

# A `proposed_plan` leg's action plays a "role" in the maneuver it names, as
# opposed to a passive "continue"/"wait" bystander. Only role-bearing actions
# need a feasibility check against the scene.
_ROLE_ACTIONS: frozenset[PlanLegAction] = frozenset({"yield", "reverse", "reroute", "cross"})


class PlanEdit(BaseModel):
    """One atomic repair operation applied while reconciling a VLM plan.

    `op` is one of three primitives, defined over positions in the ordered
    leg list: `"swap"` exchanges which robot holds two fixed positions
    (their actions stay pinned to the position, so this is a pure role
    re-assignment -- the swap gate generalized), `"reorder"` exchanges two
    whole legs' positions (each robot keeps its own action, only the
    execution order changes), and `"substitute"` changes one robot's action
    toward M3's own derived plan.
    """

    model_config = ConfigDict(frozen=True)

    op: Literal["swap", "reorder", "substitute"]
    robot_ids: tuple[str, ...]
    reason: str = Field(min_length=1)


class PlanRepairParams(BaseModel):
    """Tunable bound for the verify/repair engine, kept apart from `GroundingParams`.

    `GroundingParams` forbids unknown keys and may be serialized/hashed
    elsewhere; this is a separate, additive model so adding plan-repair
    tuning never touches that contract.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Frozen (step-7b ruling (ii), prereg-v2 (a0) build order item 7: re-swept
    # bounds 1-4 over the full 18-case `junction_clear` corpus, including
    # `recede_order_swapped` (`scripts/junction_clear_repair_bound_sweep.py`,
    # table in `docs/reports/2026-10-03-step7b-oracle-freeze.md`). No bound
    # in 1-4 reaches full repairable coverage (two depth-5 cases remain
    # m3_default even at bound=4); per the ruling's own freeze procedure
    # ("smallest full-coverage bound, else 3 with the documented tail"),
    # freezes at 3 -- which covers 11/14 repairable cases (79%), leaving
    # the two depth-5 cases (`recede_pair_full_axis_swap`,
    # `combined_wrong_pair_and_order`) and the one depth-4 case
    # (`missing_both_recede_candidates`) m3_default-by-design. This bound is
    # global (every v2 strategy's plan channel shares `PlanRepairParams`,
    # not just `junction_clear`); the step-4 two-robot head-on equivalence
    # smoke is unaffected because raising the bound only ever makes MORE
    # plans repairable, never fewer, and every swap-gate repair there costs
    # at most one edit (verified: full suite zero-delta after this change).
    #
    # RE-FROZEN AT 4 (χ-epsilon verbatim rule, RULED 2026-10-03, same
    # registered procedure): with `GroundingParams.
    # junction_recede_order_epsilon`, `recede_order_swapped` leaves the defect
    # corpus (verbatim by rule) and the two depth-5 cases drop to depth 4, so
    # bound 4 reaches full coverage of the 13 remaining repairable cases
    # (m3_default per bound 1/2/3/4: 9/5/3/0;
    # `docs/reports/2026-10-03-plan-grammar-fixes.md`). The procedure picks
    # the smallest full-coverage bound <= 4: procedure, not preference. The
    # depth-3 tail above is therefore no longer m3_default-by-design.
    max_repair_edits: int = Field(default=4, ge=0)


class VerifiedPlan(BaseModel):
    """Outcome of auditing one `CongestionDecision.proposed_plan`.

    `legs` is always a complete, scene-wide plan (every snapshot robot
    covered) ready to feed grounding; `provenance` says whether it is the
    VLM's own plan, a minimally repaired version of it, or M3's independent
    default.
    """

    model_config = ConfigDict(frozen=True)

    legs: list[ProposedPlanLeg]
    provenance: PlanProvenance
    edits: list[PlanEdit] = Field(default_factory=list)
    # Robots the VLM's plan omitted entirely, completed with a `continue` leg
    # (lenient completion); never counted as a repair edit. Populated even
    # when the plan is ultimately rejected, as a diagnostic.
    plan_completed_legs: list[str] = Field(default_factory=list)
    # Human-readable reason, set exactly when `provenance == "m3_default"`.
    rejection_reason: str | None = None
    # Structured counterpart of `rejection_reason`, for `plan_metrics`'
    # emission-rate scoring: None except when `provenance == "m3_default"`.
    rejection_stage: PlanRejectionStage | None = None


def _plan_disagrees_with_decision_fields(
    decision: CongestionDecision, legs: Sequence[ProposedPlanLeg]
) -> str | None:
    """Whether the plan's yield leg/order contradicts the decision's own fields.

    Checked ONCE against the VLM's original (pre-repair) plan only, never
    inside the repair search's acceptance check: repair is explicitly allowed
    to reassign the yield role (the swap gate generalized), so re-running
    this gate on a repair candidate would make that repair impossible.
    `yield_robot`/`crossing_order` are the model's own stated choice at
    decision time; a plan that answers differently is not a partial plan to
    complete or repair, it is a second, conflicting answer -- picking one
    over the other would be reinterpretation, so both failing together is
    treated as inconsistent instead.

    The expected yielder is `resolve_robot_order(decision)[0]` in EVERY mode,
    including `"swap"`, even when `decision.yield_robot` is unset (the
    implicit default is still "the decided yielder"). This is deliberately
    NOT mode-dependent: `"swap"` mode's flexibility is about M3's OWN repair
    re-grounding an infeasible decided yielder to a feasible alternative, not
    about a VLM plan being free to name a different robot from the start --
    the latter would let a plan silently override v1's pre-gate yielder in
    the common two-robot head-on, breaking the "v2 changes no v1 outcome
    semantics there" guarantee at the one place it matters most. A plan that
    wants a different yielder is only honored via feasibility-driven REPAIR
    (`_repair_plan`'s `swap`), never by starting from one.

    Args:
        decision: The decision the plan proposes to refine.
        legs: The VLM's own plan, after lenient completion.

    Returns:
        A reason string on disagreement, else None (including when the
        decision sets neither field, or the strategy is not `yield`).
    """
    if decision.strategy != "yield":
        return None
    yield_legs = [leg.robot_id for leg in legs if leg.action == "yield"]
    expected_yielder = resolve_robot_order(decision)[0]
    if len(yield_legs) == 1 and yield_legs[0] != expected_yielder:
        return (
            f"plan's yield leg ({yield_legs[0]!r}) disagrees with the decision's "
            f"own yield_robot ({expected_yielder!r})"
        )
    if decision.crossing_order is not None:
        plan_order = [leg.robot_id for leg in legs if leg.action == "cross"]
        expected = [rid for rid in decision.crossing_order if rid != expected_yielder]
        if plan_order and set(plan_order) == set(expected) and plan_order != expected:
            return (
                f"plan's crossing order {plan_order!r} disagrees with the decision's "
                f"own crossing_order-derived order {expected!r}"
            )
    return None


def _is_consistent(strategy: str, legs: Sequence[ProposedPlanLeg]) -> bool:
    """Whether `legs` refines `strategy` (the (a0) consistency rule).

    Only the strategies the design spec names carry a constraint
    (`yield` -> exactly one `yield` leg, `temporary_wait` -> at least one
    `wait` leg, `reroute` -> at least one `reroute` leg, `junction_clear` ->
    at least one `reverse` or `yield` leg); `reverse`, `convoy`,
    `priority_override` and `none` are left unconstrained because the spec is
    silent on them -- inventing a rule there would be reinterpretation, not
    verification.

    Args:
        strategy: The decision's own strategy token (never the alias target).
        legs: The complete, scene-wide candidate plan.

    Returns:
        True when `legs` is an acceptable refinement of `strategy`.
    """
    counts = Counter(leg.action for leg in legs)
    if strategy == "yield":
        return counts["yield"] == 1
    if strategy == "reroute":
        return counts["reroute"] >= 1
    if strategy == "temporary_wait":
        return counts["wait"] >= 1
    if strategy == "junction_clear":
        return counts["reverse"] >= 1 or counts["yield"] >= 1
    return True


class _PlanYieldVerdict(NamedTuple):
    # The one robot whose `yield` leg dispatch executes (None: dispatch
    # refuses the yield), and the reason any other yield leg is infeasible.
    yielder_id: str | None
    reason: str


class _PlanDispatchOutcome(NamedTuple):
    # The alias-resolved yield decision dispatch grounds, and what dispatch
    # does with it (`_resolve_yield_outcome`): the one derivation the plan
    # verdicts read (prereg-v3 A16(v), A17, A18, A21).
    working: CongestionDecision
    outcome: "_YieldOutcome"


# Edit-reason prefix of a plan leg substituted to `wait` because dispatch
# holds its robot outside the yield's lane conflict (prereg-v3 A21, A18
# residual (1)); `plan_metrics` separates these repairs by it.
LANE_SCOPED_HOLD_PREFIX = "lane_scoped hold:"


def _plan_dispatch_outcome(
    view: GroundingView,
    snapshot: SnapshotFrame,
    *,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    priorities: Mapping[str, int] | None,
    grounding_params: GroundingParams | None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> _PlanDispatchOutcome | None:
    """The derived pipeline's yield outcome, for the plan verdicts to read.

    Resolved through `view` and `_resolve_yield_outcome`, the call chain
    `_yield_default_actions` derives the default plan from, inside
    `resolve_yield_roles`' partner-retry domain (`_partner_retry_applies`).

    Args:
        view: The grounding view the decision is grounded through.
        snapshot: Scene frame supplying every robot's position.
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode.
        priorities: M5's registry priorities, for the strategy alias.
        grounding_params: M3's derived-mode grounding parameters.
        goal_references: Robot id -> current task node, as handed to the
            grounder (read only by the escort/park filter).

    Returns:
        None outside the retry's domain or when the (alias-resolved)
        decision is not a yield; otherwise the yield decision and its
        dispatched outcome.
    """
    geometry = view.geometry
    if not _partner_retry_applies(yield_feasibility_mode, grounding_params, geometry):
        return None
    alias = resolve_strategy_alias(
        view.decision, snapshot, geometry=geometry, priorities=priorities
    )
    working = alias.decision if alias is not None else view.decision
    if working.strategy != "yield":
        return None
    positions = {state.robot_id: (state.x, state.y) for state in snapshot.robots}
    outcome = _resolve_yield_outcome(
        working,
        snapshot,
        positions,
        geometry,
        static_obstacles,
        yield_feasibility_mode,
        grounding_params,
        goal_references,
    )
    return _PlanDispatchOutcome(working, outcome)


def _plan_off_lane_holds(dispatched: _PlanDispatchOutcome | None) -> tuple[str, ...]:
    """The robots dispatch holds on a `wait` outside the yield's lane conflict.

    prereg-v3 A21 (A18 residual (1)): under a dynamic lane view
    `resolve_yield_roles` moves every robot outside the lane conflict from
    the crossing order to `YieldRoles.off_lane` (`order=lane_scoped:<ids>`),
    and an executed yield holds them on a plain `wait` beside it
    (`_ground_derived`, `_yield_default_actions`). The set is read from the
    same outcome as the yielder verdict (A18's identity rule), never
    re-derived and never parsed from the degradation tag.

    Args:
        dispatched: `_plan_dispatch_outcome`'s result.

    Returns:
        The final roles' `off_lane` robots when dispatch executes the yield;
        empty outside the retry's domain, for a non-yield, and when dispatch
        refuses the yield or reroutes the yielder (every robot then waits,
        and the yield leg is the mismatch, not the hold).
    """
    if dispatched is None:
        return ()
    outcome = dispatched.outcome
    if outcome.refusal_reason is not None or outcome.reroutes:
        return ()
    return tuple(outcome.roles.off_lane)


def _plan_yield_verdict(
    view: GroundingView,
    model_decision: CongestionDecision,
    dispatched: _PlanDispatchOutcome | None,
) -> _PlanYieldVerdict | None:
    """The derived pipeline's final yielder, as a verdict on a plan's yield leg.

    prereg-v3 A16(v) and A17: dispatch re-grounds a yield in two layers
    the room check does not model. The grounding view may hand the yield
    to another robot (`heading_regrounded`, `rear_regrounded`,
    `node_handoff_regrounded`), and `resolve_yield_roles`' partner retry
    may then yield the partner of a kept yielder with no executable
    retreat (`sweep_regrounded`) or refuse the yield. The verdict is read
    from `view` and `_resolve_yield_outcome` (`_plan_dispatch_outcome`),
    the call chain `_yield_default_actions` derives the default plan from,
    so a plan leg faces the same final yielder dispatch executes,
    whichever layer chose it. The test is identity, not a tag list, so a
    new re-grounding layer in that chain is covered without touching this
    function.

    Args:
        view: The grounding view the decision is grounded through.
        model_decision: The model's own decision, whose yielder
            (`resolve_robot_order(...)[0]`) a consistent plan names
            (`_plan_disagrees_with_decision_fields`).
        dispatched: `_plan_dispatch_outcome`'s result for `view`.

    Inside the retry's domain a yield reroutes only when the escort/park
    filter left no candidate (prereg-v3 A29 item (i)): every other reroute
    cause already triggered the retry. Dispatch then executes no yield, so
    the verdict is the reroute's, as for the retry's refusal.

    Returns:
        None outside the retry's domain, for a non-yield, for any
        dispatched outcome that is not a yield except the retry's refusal
        and the yielder's reroute (other refusals keep the checks that
        model them), and when the final yielder is the model's own.
        Otherwise the final yielder, or None as `yielder_id` when dispatch
        refuses or reroutes the yield.
    """
    if dispatched is None:
        return None
    working, outcome = dispatched
    roles = outcome.roles
    if outcome.refusal_reason is not None:
        if outcome.refusal_reason.startswith(_NO_EXECUTABLE_RETREAT):
            return _PlanYieldVerdict(yielder_id=None, reason=outcome.refusal_reason)
        return None
    if outcome.reroutes:
        return _PlanYieldVerdict(
            yielder_id=None,
            reason=f"yield degrades to reroute: {roles.yielder_id} {outcome.reroute_reason}",
        )
    named = resolve_robot_order(model_decision if model_decision.strategy == "yield" else working)
    if roles.yielder_id == named[0]:
        return None
    view_regroundings = [tag for tag in view.tags if _REGROUNDED_MARK in tag]
    parts = []
    if view_regroundings:
        parts.append(
            f"dispatch yields {roles.yielder_id}, not {named[0]} "
            f"({', '.join(view_regroundings)})"
        )
    if roles.regrounded_reason is not None:
        parts.append(roles.regrounded_reason.removeprefix("yield re-grounded: "))
    reason = "; ".join(parts) or f"dispatch yields {roles.yielder_id}, not {named[0]}"
    return _PlanYieldVerdict(yielder_id=roles.yielder_id, reason=reason)


def _plan_problems(
    legs: Sequence[ProposedPlanLeg],
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    grounding_params: GroundingParams | None = None,
    plan_yield_verdict: _PlanYieldVerdict | None = None,
    off_lane_holds: Sequence[str] = (),
    queued_crossers: Sequence[str] = (),
    priorities: Mapping[str, int] | None = None,
) -> list[tuple[int, str]]:
    """Leg-by-leg feasibility audit, reusing M3's existing grounding checks.

    `yield_feasibility_mode` gates the room/obstacle check: `"off"` never
    checks it at all (v1's ungated behaviour -- a room-infeasible yielder is
    still accepted). `"swap"` and `"refuse"` both check whichever robot the
    CANDIDATE currently assigns the `yield` role -- they do not differ in
    WHICH robot is checked (a plan may legitimately name a yielder
    `decision.yield_robot` never committed to, via
    `_plan_disagrees_with_decision_fields`'s own
    `resolve_robot_order(decision)[0]` baseline, which both modes then
    validate identically); they differ in what happens on failure.
    `"swap"`'s `_ops` may then try a DIFFERENT robot via a `swap` edit.
    `"refuse"`'s `_ops` excludes any yield-touching `swap`
    (`yield_feasibility_mode != "swap"`), so an infeasible candidate there
    can only fall through to `m3_default` -- substitution cannot rescue it
    either, since removing the sole `yield` leg breaks the strategy's own
    consistency rule. This matches `_apply_yield_feasibility`'s `"refuse"`
    branch, which also never considers an alternative.

    The corridor same-side refusal is evaluated AFTER the room check, against
    whichever robot the CANDIDATE currently assigns the `yield` role (v1:
    `_ground_legacy` runs its own same-side check against `robot_ids[0]`
    only after `_apply_yield_feasibility` has already possibly reassigned
    it) -- so unlike the room check this one DOES move with a `swap` edit.
    The `reverse` same-side refusal instead keys on the decision's first two
    involved robots, fixed regardless of which of them still holds a
    `reverse` leg in the candidate (matching `_ground_legacy`'s own
    `robot_ids[0]`/`robot_ids[1]` pairing for `reverse`, which never
    reorders): substituting one of the pair away to `wait` must not silently
    dissolve the refusal for the one still holding `reverse` alone.

    Args:
        legs: Complete, scene-wide candidate plan.
        decision: The decision the plan proposes to refine.
        snapshot: Scene frame supplying every robot's position.
        geometry: Declared scene geometry; several checks are a no-op
            without it (nothing to verify against, same as the legacy gate).
        static_obstacles: Fixed obstacles the yield room check scores against.
        yield_feasibility_mode: The yield feasibility gate mode.
        grounding_params: M3's derived-mode grounding parameters (the chi
            weights); None uses the placeholder default. Only consulted by
            the `junction_clear` recede-set audit below, to recompute the
            SAME chi order `ground_junction_clear_phases` will dispatch.
        plan_yield_verdict: The derived pipeline's final yielder
            (`_plan_yield_verdict`); a `yield` leg on any robot but its
            `yielder_id` fails with its reason unless an earlier check
            already failed it. None adds no check.
        off_lane_holds: Robots dispatch holds on a `wait` outside the
            yield's lane conflict (`_plan_off_lane_holds`); a `cross` or
            `continue` leg on one fails with a `LANE_SCOPED_HOLD_PREFIX`
            reason. Empty adds no check.
        queued_crossers: Robots dispatch holds as added queued crossers
            (`queued_crosser_outcome(...).added`); any leg but `cross` on one
            fails with a `QUEUED_CROSSER_PREFIX` reason. Empty adds no check.
        priorities: M5's registry priorities, read only by the yield back-out
            guard audit to resolve a `priority_override` / `convoy` alias as
            dispatch does; None (the default) resolves no `priority_override`.

    Returns:
        `(index, reason)` pairs into `legs` for every leg that fails a check;
        empty when every leg passes.
    """
    positions = {state.robot_id: (state.x, state.y) for state in snapshot.robots}
    problems: list[tuple[int, str]] = []
    active_idx = [i for i, leg in enumerate(legs) if leg.action != "continue"]
    involved = list(decision.involved_robots)

    if decision.strategy == "yield":
        # Exemption pairing: every robot the decision involves must hold a
        # role in the yield (the yielder or a crosser), never a bystander
        # `continue` -- an omitted robot is lenient completion (never
        # reaches here with `continue`+involved together by construction
        # except as a VLM-authored leg), but an explicit `continue` for an
        # involved robot under-specifies the resolution. A robot dispatch
        # holds off the lane is reported once, by the hold check below.
        for i, leg in enumerate(legs):
            if (
                leg.action == "continue"
                and leg.robot_id in involved
                and leg.robot_id not in off_lane_holds
            ):
                problems.append(
                    (i, f"{leg.robot_id} is involved in the yield but marked continue")
                )

    for i, leg in enumerate(legs):
        # prereg-v3 A21: dispatch holds a lane-scoped off-lane robot on a
        # `wait` beside the yield, so a plan crossing it (or leaving it to
        # `continue`, which `active_idx` would otherwise skip) names an
        # action nobody commands. A yield leg here is the yielder verdict's.
        if leg.robot_id in off_lane_holds and leg.action in ("cross", "continue"):
            problems.append(
                (
                    i,
                    f"{LANE_SCOPED_HOLD_PREFIX} dispatch holds {leg.robot_id} outside "
                    "the yield's lane conflict",
                )
            )
        # Queued corridor-crosser hold: dispatch holds this robot on a linked
        # wait in the crossing order (projected as `cross`), so any other leg
        # names an action nobody commands.
        if leg.robot_id in queued_crossers and leg.action != "cross":
            problems.append(
                (
                    i,
                    f"{QUEUED_CROSSER_PREFIX} dispatch holds {leg.robot_id} in the "
                    "yield's crossing order (goal across the corridor)",
                )
            )

    yield_idx = [i for i in active_idx if legs[i].action == "yield"]
    cross_idx = [i for i in active_idx if legs[i].action == "cross"]

    def _room_shortfall(robot_id: str, partner_id: str | None) -> str | None:
        position = positions.get(robot_id)
        partner_position = positions.get(partner_id) if partner_id else None
        if geometry is None or position is None or partner_position is None:
            return None
        lane = geometry.lane_robots
        if lane is not None:
            # As in `_apply_yield_feasibility`: a dynamic lane defines a
            # retreat for its own pair only, measured against each other.
            if robot_id not in lane:
                return f"{robot_id} is off the dynamic lane {lane[0]}/{lane[1]}"
            partner_position = positions.get(lane[1] if robot_id == lane[0] else lane[0])
            if partner_position is None:
                return None
            if geometry.lane_heading_rad is not None and robot_id != lane[0]:
                # As the gate scores a heading lane: only its arriver backs
                # along it (A20(2)).
                return f"{robot_id} is the node-handoff occupant of {lane[0]}'s heading lane"
        robot_geometry, arm_side = arm_geometry(geometry, robot_id)
        axis_index = 0 if robot_geometry.corridor.axis == "x" else 1
        side = (
            arm_side
            if arm_side is not None
            else _passer_relative_side(robot_geometry, position, partner_position, axis_index)
        )
        if yield_feasible(position, side, static_obstacles, robot_geometry):
            return None
        room = yield_retreat_room_m(position, side, static_obstacles, robot_geometry)
        return (
            f"{robot_id} has {_room_text(room)} retreat room "
            f"< {required_room_m(robot_geometry):.2f} m required"
        )

    if geometry is not None and yield_feasibility_mode != "off" and yield_idx and involved:
        # Checked against whoever the CANDIDATE currently assigns the yield
        # leg to -- identically for "swap" and "refuse". The two modes do
        # not differ in WHICH robot's room is checked (a plan may legitimately
        # name a yielder `decision.yield_robot` never committed to, e.g. when
        # it is unset; that choice is then "the decided yielder" as far as
        # this plan goes, exactly like `_apply_yield_feasibility`'s own
        # `robot_ids[0]` is whatever `resolve_robot_order` resolved it to).
        # They differ in what happens when that check fails: "swap" lets a
        # `swap` repair edit try a different robot (`_ops` gates this);
        # "refuse" does not, so an infeasible candidate here can only fall
        # through to `m3_default` (never substituted into consistency either,
        # since removing the sole `yield` leg breaks the strategy's own
        # consistency rule) -- matching `_apply_yield_feasibility`'s own
        # `"refuse"` branch, which never considers an alternative.
        order = resolve_robot_order(decision)

        def _other_in_order(robot_id: str) -> str | None:
            return next((rid for rid in order if rid != robot_id), None)

        for i in yield_idx:
            robot_id = legs[i].robot_id
            reason = _room_shortfall(robot_id, _other_in_order(robot_id))
            if reason is not None:
                problems.append((i, reason))

    if plan_yield_verdict is not None:
        # A16(v), A17: the yielder the room check keeps may not be the one
        # dispatch yields (a view handover or the partner retry moved the
        # yield), or dispatch yields nobody. A leg the room check already
        # failed keeps that reason: the room gate's own swap stays as logged.
        flagged = {i for i, _ in problems}
        for i in yield_idx:
            if i not in flagged and legs[i].robot_id != plan_yield_verdict.yielder_id:
                problems.append((i, plan_yield_verdict.reason))

    if geometry is not None and yield_idx and involved:
        # Partner is the first OTHER involved robot regardless of its
        # CURRENT action (v1's `robot_ids[1:]`-based pairing is unaffected by
        # a wait-fan-out substitution already applied to it) -- gating on
        # "first cross leg" instead would let a same-side-blocked yield slip
        # through the moment its partner is substituted to `wait`.
        yielder_id = legs[yield_idx[0]].robot_id
        partner_id = next((rid for rid in involved if rid != yielder_id), None)
        yielder_position = positions.get(yielder_id)
        partner_position = positions.get(partner_id) if partner_id else None
        if partner_id is not None and yielder_position is not None and partner_position is not None:
            yielder_geometry = arm_geometry(geometry, yielder_id)[0]
            if _beyond_corridor_same_side(yielder_position, partner_position, yielder_geometry):
                reason = (
                    f"{yielder_id}/{partner_id} both outside the corridor on the "
                    "same side; a reverse would traverse it"
                )
                problems.append((yield_idx[0], reason))
                partner_idx = next(
                    (i for i in active_idx if legs[i].robot_id == partner_id), None
                )
                if partner_idx is not None and legs[partner_idx].action != "continue":
                    problems.append((partner_idx, reason))

    if decision.strategy == "reverse" and geometry is not None and len(involved) >= 2:
        first_id, second_id = involved[0], involved[1]
        first_position, second_position = positions.get(first_id), positions.get(second_id)
        if (
            first_position is not None
            and second_position is not None
            and _beyond_corridor_same_side(first_position, second_position, geometry)
        ):
            reason = (
                f"{first_id}/{second_id} both outside the corridor on the same side; "
                "a reverse would traverse it"
            )
            for i in active_idx:
                if legs[i].robot_id in (first_id, second_id) and legs[i].action == "reverse":
                    problems.append((i, reason))

    if decision.strategy == "reverse":
        # Dispatch refuses the whole reverse when any involved robot's backup
        # leg is blocked, so every reverse leg of an involved robot fails.
        hits = _reverse_obstacle_refusal(
            resolve_robot_order(decision), snapshot, geometry, grounding_params, static_obstacles
        )
        if hits:
            reason = (
                f"{hits[0].robot_id}'s backup enters {hits[0].obstacle_id} after "
                f"{hits[0].clear_m:.3f} m ({reverse_hits_obstacle_reason(hits[0])})"
            )
            for i in active_idx:
                if legs[i].robot_id in involved and legs[i].action == "reverse":
                    problems.append((i, reason))

    backout_alias = (
        resolve_strategy_alias(decision, snapshot, geometry=geometry, priorities=priorities)
        if grounding_params is not None and grounding_params.yield_backout_obstacle_guard
        else None
    )
    backout_decision = backout_alias.decision if backout_alias is not None else decision
    if (
        backout_decision.strategy == "yield"
        and yield_idx
        and grounding_params is not None
        and grounding_params.yield_backout_obstacle_guard
    ):
        # Dispatch refuses the whole yield into the wait fan-out when the
        # yielder's back-out leg is blocked, so every yield leg fails; an
        # aliased strategy is resolved first, as dispatch grounds its yield.
        outcome = _resolve_yield_outcome(
            backout_decision,
            snapshot,
            positions,
            geometry,
            static_obstacles,
            yield_feasibility_mode,
            grounding_params,
        )
        if outcome.refusal_reason is not None and (
            f"({BACKOUT_HITS_OBSTACLE_REASON}:" in outcome.refusal_reason
        ):
            flagged = {i for i, _ in problems}
            for i in yield_idx:
                if i not in flagged:
                    problems.append((i, outcome.refusal_reason))

    if cross_idx:
        if not yield_idx or yield_idx[0] > cross_idx[0]:
            problems.append(
                (cross_idx[0], "cross leg has no preceding yield leg to release it")
            )
        elif geometry is not None:
            yielder_id = legs[yield_idx[0]].robot_id
            cross_robot_ids = [legs[i].robot_id for i in cross_idx]
            refusal = (
                _first_passer_refusal(yielder_id, cross_robot_ids, positions)
                if len(cross_robot_ids) > 1
                else None
            )
            if refusal is not None:
                problems.append((cross_idx[0], refusal))
            filtered = _junction_same_axis_order(cross_robot_ids, yielder_id, geometry)
            if filtered != cross_robot_ids:
                dropped = set(cross_robot_ids) - set(filtered)
                for i in cross_idx:
                    if legs[i].robot_id in dropped:
                        problems.append(
                            (i, f"{legs[i].robot_id} held opposite a same-axis partner (J1)")
                        )

    if decision.strategy == "junction_clear" and geometry is not None:
        # (a) Grounding's "recede before yield/cross": a recede candidate's
        # `reverse` leg (a `maneuver_geometry.rank_recede_candidates`
        # candidate) must precede every yield-axis `yield`/`cross` leg in
        # list order -- the plan's own analogue of M5's phased dispatch
        # (`ground_junction_clear_phases` never dispatches the yield-axis
        # phase until every recede leg it grounds has resolved). A VLM plan
        # that lists them the other way around is infeasible, not merely
        # suboptimal: the yield-axis escort would run while a recede
        # candidate is still 0.24-0.34 m away, unexempted by
        # `admitted_partners` outside its own command.
        recede_candidates = set(_junction_recede_candidates(decision, geometry))
        recede_idx = [
            i
            for i in active_idx
            if legs[i].robot_id in recede_candidates and legs[i].action == "reverse"
        ]
        later_idx = [
            i
            for i in active_idx
            if legs[i].robot_id not in recede_candidates and legs[i].action in ("yield", "cross")
        ]
        if recede_idx and later_idx:
            last_recede = max(recede_idx)
            for i in later_idx:
                if i < last_recede:
                    problems.append(
                        (
                            i,
                            f"{legs[i].robot_id}'s {legs[i].action} leg precedes a recede "
                            "leg; junction_clear recedes before it yields/crosses",
                        )
                    )

        # Freeze-blocking finding 1 (2026-10-02 IB10 composite smoke, step-4
        # sweep + run B live): the recede-before-yield check above only
        # verifies RELATIVE POSITION; it never checks WHICH robots hold the
        # recede legs (a plan naming the yield-axis pair as the recede set
        # verifies `vlm_verbatim`, a metric hole) or the ORDER BETWEEN the
        # two recede legs themselves (run B's live dispatch order, the
        # opposite of its own proposed plan, also verified `vlm_verbatim`).
        # The recede set is a structural precondition of the geometry
        # (`_junction_recede_candidates`), not something the VLM gets to
        # choose, and its dispatch order is `rank_recede_candidates`' chi
        # order on this SAME snapshot -- recomputed here, never re-derived,
        # so this audit flags exactly the plans `ground_junction_clear_phases`
        # would actually dispatch differently from.
        if recede_candidates:
            wrong_membership_idx = [i for i in active_idx if legs[i].action == "reverse"
                                     and legs[i].robot_id not in recede_candidates]
            for i in wrong_membership_idx:
                problems.append(
                    (
                        i,
                        f"{legs[i].robot_id} holds a reverse leg but is not a structural "
                        "recede candidate (off the yield axis); junction_clear's recede "
                        "set is fixed by geometry, not chosen by the plan",
                    )
                )
            missing_candidate_idx = [
                i
                for i, leg in enumerate(legs)
                if leg.robot_id in recede_candidates and leg.action != "reverse"
            ]
            for i in missing_candidate_idx:
                problems.append(
                    (
                        i,
                        f"{legs[i].robot_id} is a structural recede candidate but holds "
                        f"{legs[i].action!r} instead of reverse",
                    )
                )
            if not wrong_membership_idx and not missing_candidate_idx:
                recede_order_idx = [
                    i
                    for i in active_idx
                    if legs[i].robot_id in recede_candidates and legs[i].action == "reverse"
                ]
                if len(recede_order_idx) >= 2:
                    chi_params = (
                        grounding_params if grounding_params is not None else GroundingParams()
                    )
                    chi_order = rank_recede_candidates(
                        snapshot, sorted(recede_candidates), geometry, chi_params
                    )
                    actual_order = [legs[i].robot_id for i in recede_order_idx]
                    # χ-epsilon verbatim rule (RULED 2026-10-03): an order
                    # within `junction_recede_order_epsilon` of chi's is the
                    # same equivalence class, so it is not a problem here.
                    # Verification only -- dispatch stays in chi order (unless
                    # R3.3's `model_when_verified` dispatches this verbatim
                    # plan's own order), and `junction_clear_dispatch_match`
                    # records the divergence as `order_equivalent`. The
                    # recede SET audit above stays strict.
                    if not recede_orders_equivalent(
                        snapshot, actual_order, chi_order, geometry, chi_params
                    ):
                        for i in recede_order_idx:
                            problems.append(
                                (
                                    i,
                                    f"recede order {actual_order!r} disagrees with the "
                                    f"chi-ranked order {chi_order!r}",
                                )
                            )
    return problems


def _derived_yield_degrades_to_reroute(
    snapshot: SnapshotFrame,
    roles: YieldRoles,
    grounding_params: GroundingParams,
    geometry: SceneGeometry,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> str | None:
    """Why DERIVED-mode grounding would reroute this yield instead (ruling 3).

    Reuses `prepare_filtered_retreat_selection` and `derive_escort_distance`,
    exactly as `_ground_derived` does, so this can never drift from the
    shipped degradation logic. Checked against the best-ranked candidate
    (`selection.candidates[0]`), matching `_ground_derived` with no stage-2
    `retreat_choice` -- this engine accepts none. With
    `escort_park_clearance` the selection is the filtered one dispatch
    grounds (prereg-v3 A29 item (i)), so a yield none of whose candidates
    clears its park point is the escort_hits_park reroute dispatch takes.
    The post-selection backstop is not modelled: it re-sweeps the filtered
    survivor's leg, which the filter already cleared.

    Args:
        snapshot: Scene frame supplying every robot's position.
        roles: The gated yield roles (`resolve_yield_roles`'s non-refused
            output).
        grounding_params: M3's derived-mode grounding parameters.
        geometry: Declared scene geometry.
        static_obstacles: Fixed obstacles, as `_ground_derived` passes them.
        goal_references: Robot id -> current task node, as handed to the
            grounder (read only by the escort/park filter).

    Returns:
        The reason, phrased after the yielder's id, when the backup is
        infeasible, no candidate survives the sweep or the escort/park
        filter, or the best candidate's escort is infeasible -- the
        conditions `_ground_derived` checks before calling
        `_reroute_yielder`; None when the yield grounds.
    """
    return _derived_reroute_reason(
        snapshot,
        roles,
        grounding_params,
        geometry,
        static_obstacles,
        escort_park=True,
        goal_references=goal_references,
    )


def _derived_reroute_reason(
    snapshot: SnapshotFrame,
    roles: YieldRoles,
    grounding_params: GroundingParams,
    geometry: SceneGeometry,
    static_obstacles: Sequence[StaticObstacleInput],
    *,
    escort_park: bool,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> str | None:
    # Why `_ground_derived` would reroute this yield (best-ranked candidate,
    # no stage-2 choice), phrased after the yielder's id; None when it would
    # ground the yield. `escort_park` False reads the unfiltered selection:
    # the A15(iv) trigger for the gate-kept yielder (`resolve_yield_roles`).
    selection = (
        prepare_filtered_retreat_selection(
            snapshot,
            roles.yielder_id,
            roles.crossing_order,
            grounding_params,
            geometry=geometry,
            static_obstacles=static_obstacles,
            goal_references=goal_references,
        )
        if escort_park
        else prepare_retreat_selection(
            snapshot,
            roles.yielder_id,
            roles.crossing_order,
            grounding_params,
            geometry=geometry,
            static_obstacles=static_obstacles,
        )
    )
    if not selection.backup.feasible:
        return f"has no in-band backup ({selection.backup.reason})"
    if not selection.candidates and selection.escort_park_infeasible:
        return (
            "has no retreat candidate clearing its park point "
            f"({', '.join(selection.escort_park_infeasible)})"
        )
    if not selection.candidates and selection.escort_obstacle_infeasible:
        return (
            "has no retreat candidate whose escort clears the static obstacles "
            f"({', '.join(selection.escort_obstacle_infeasible)})"
        )
    if not selection.candidates:
        return "has no retreat candidate surviving the sweep"
    chosen = selection.candidates[0]
    escort = derive_escort_distance(
        snapshot,
        roles.crossing_order[0],
        (chosen.x, chosen.y),
        grounding_params,
        geometry=geometry,
        yielder_id=roles.yielder_id,
    )
    if not escort.feasible:
        return f"has no in-band escort ({escort.reason})"
    return None


class _YieldOutcome(NamedTuple):
    # What dispatch does with a yield: the final roles, the refusal (wait
    # fan-out) if any, else whether the yielder degrades to a reroute.
    roles: YieldRoles
    refusal_reason: str | None
    reroutes: bool
    # Why the yielder reroutes (`_derived_yield_degrades_to_reroute`), set
    # exactly when `reroutes`.
    reroute_reason: str | None = None


def _resolve_yield_outcome(
    working: CongestionDecision,
    snapshot: SnapshotFrame,
    positions: Mapping[str, tuple[float, float]],
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    grounding_params: GroundingParams | None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> _YieldOutcome:
    # The one derivation of a yield's dispatched outcome, shared by the
    # default plan (`_yield_default_actions`) and the plan verdict
    # (`_plan_yield_verdict`, prereg-v3 A17).
    roles = resolve_yield_roles(
        working,
        snapshot,
        geometry=geometry,
        static_obstacles=static_obstacles,
        yield_feasibility_mode=yield_feasibility_mode,
        params=grounding_params,
        goal_references=goal_references,
    )
    # `resolve_yield_roles` does not itself apply the legacy multi-passer
    # nearest-first refusal (`_ground_legacy`'s own check, not duplicated
    # there either): apply it here so a 3+-robot default plan refuses
    # exactly where `_ground_legacy` would.
    multi_passer_refusal = (
        _first_passer_refusal(roles.yielder_id, roles.crossing_order, positions)
        if roles.refusal_reason is None and len(roles.crossing_order) > 1
        else None
    )
    refusal = roles.refusal_reason if roles.refusal_reason is not None else multi_passer_refusal
    if refusal is not None:
        return _YieldOutcome(roles, refusal, False)
    reroute_reason = (
        _derived_yield_degrades_to_reroute(
            snapshot, roles, grounding_params, geometry, static_obstacles, goal_references
        )
        if grounding_params is not None
        and grounding_params.mode == "derived"
        and geometry is not None
        else None
    )
    if reroute_reason is None and grounding_params is not None:
        backout_refusal = _yield_backout_outcome_refusal(
            snapshot, roles, grounding_params, geometry, static_obstacles, goal_references
        )
        if backout_refusal is not None:
            return _YieldOutcome(roles, backout_refusal, False)
    return _YieldOutcome(roles, None, reroute_reason is not None, reroute_reason)


def _yield_backout_outcome_refusal(
    snapshot: SnapshotFrame,
    roles: YieldRoles,
    grounding_params: GroundingParams,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    goal_references: Mapping[str, tuple[float, float]] | None,
) -> str | None:
    # The back-out guard on the leg dispatch would send for a yield that
    # grounds (`_ground_derived`): the filtered selection's shared backup.
    if (
        grounding_params.mode != "derived"
        or not grounding_params.yield_backout_obstacle_guard
        or geometry is None
        or not static_obstacles
        or not roles.crossing_order
    ):
        return None
    selection = prepare_filtered_retreat_selection(
        snapshot,
        roles.yielder_id,
        roles.crossing_order,
        grounding_params,
        geometry=geometry,
        static_obstacles=static_obstacles,
        goal_references=goal_references,
    )
    if not selection.candidates:
        return None
    hit = _yield_backout_obstacle_hit(
        snapshot,
        roles.yielder_id,
        roles.crossing_order[0],
        selection.candidates[0].backup_m,
        geometry,
        grounding_params,
        static_obstacles,
    )
    return _yield_backout_refusal_reason(hit) if hit is not None else None


def _yield_default_actions(
    working: CongestionDecision,
    snapshot: SnapshotFrame,
    positions: Mapping[str, tuple[float, float]],
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    grounding_params: GroundingParams | None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> tuple[dict[str, PlanLegAction], list[str]]:
    """The `yield` branch of `_derive_default_plan`'s default-plan derivation.

    Extracted so `junction_clear`'s yield-axis phase, and its fallback to
    plain `yield` (`_junction_clear_default_actions`), run through the
    IDENTICAL derivation an ordinary `yield` decision gets -- never a second
    implementation that could drift from it.

    Args:
        working: A decision with `strategy == "yield"` (the alias-resolved
            decision, or a `junction_clear` sub-decision rebuilt as one --
            see `_junction_clear_default_actions`).
        snapshot: Scene frame supplying every tracked robot and its position.
        positions: `{robot_id: (x, y)}` from `snapshot`, precomputed once by
            the caller.
        geometry: Declared scene geometry, or None for the legacy fallback.
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode.
        grounding_params: M3's derived-mode grounding parameters, or None.
        goal_references: Robot id -> current task node, as handed to the
            grounder (read only by the escort/park filter).

    Returns:
        `(actions, ordered)`: per-robot action overrides for every robot this
        branch assigns a leg to, and those robots in execution order.
    """
    outcome = _resolve_yield_outcome(
        working,
        snapshot,
        positions,
        geometry,
        static_obstacles,
        yield_feasibility_mode,
        grounding_params,
        goal_references,
    )
    roles = outcome.roles
    actions: dict[str, PlanLegAction] = {}
    if outcome.refusal_reason is not None:
        for robot_id in roles.robot_ids:
            actions[robot_id] = "wait"
        return actions, list(roles.robot_ids)
    if outcome.reroutes:
        # Mirrors `_reroute_yielder`'s dispatch shape exactly: the yielder
        # reroutes, every crossing-order (and off-lane) robot waits.
        actions[roles.yielder_id] = "reroute"
        for robot_id in [*roles.crossing_order, *roles.off_lane]:
            actions[robot_id] = "wait"
        return actions, [roles.yielder_id, *roles.crossing_order, *roles.off_lane]
    actions[roles.yielder_id] = "yield"
    for robot_id in roles.crossing_order:
        actions[robot_id] = "cross"
    # A lane-scoped yield holds its off-lane robots on a plain wait.
    for robot_id in roles.off_lane:
        actions[robot_id] = "wait"
    return actions, [roles.yielder_id, *roles.crossing_order, *roles.off_lane]


def _as_yield_decision(
    working: CongestionDecision, involved_robots: Sequence[str] | None = None
) -> CongestionDecision:
    """Rebuild `working` as a `strategy == "yield"` decision for `_yield_default_actions`.

    `resolve_yield_roles` raises on any decision whose `strategy != "yield"`;
    this is the one place `junction_clear`'s default-plan derivation
    (`_junction_clear_default_actions`) crosses that boundary, always via an
    explicit rebuild, never by mutating `working.strategy` in place.

    Args:
        working: The alias-resolved decision to rebuild.
        involved_robots: The sub-decision's involved robots, or None to keep
            `working.involved_robots` unchanged (the plain-yield fallback).

    Returns:
        A copy with `strategy="yield"`, `involved_robots` as given,
        `yield_robot` carried over only if it is still involved, and
        `crossing_order` cleared (the restricted robot set may not be a
        permutation of the original order; `resolve_yield_roles` falls back
        to its own implicit order either way, so clearing avoids a spurious
        `order=default:non_permutation` degradation tag). A grounding caller
        marks a cleared model order with `_tag_discarded_order`
        (`order=discarded_yield_axis`), never `order=implicit`.
    """
    robots = list(working.involved_robots) if involved_robots is None else list(involved_robots)
    yield_robot = working.yield_robot if working.yield_robot in robots else None
    return working.model_copy(
        update={
            "strategy": "yield",
            "involved_robots": robots,
            "yield_robot": yield_robot,
            "crossing_order": None,
        }
    )


def _tag_discarded_order(command: dict[str, Any], original: CongestionDecision) -> dict[str, Any]:
    """Mark a command grounded from `_as_yield_decision(original)` whose order was discarded.

    Replaces `order=implicit` (which there would claim no order was given)
    with `order=discarded_yield_axis`, or appends that tag when the yield
    axis had too few passers for `order=implicit` to fire. No-op when
    `original` gave no `crossing_order`.
    """
    if original.crossing_order is None:
        return command
    tags = list(command.get("degradations", []))
    marker = "order=discarded_yield_axis"
    if "order=implicit" in tags:
        tags = [marker if tag == "order=implicit" else tag for tag in tags]
    else:
        tags.append(marker)
    return _with_degradations(command, tags)


def _junction_clear_default_actions(
    working: CongestionDecision,
    snapshot: SnapshotFrame,
    positions: Mapping[str, tuple[float, float]],
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    grounding_params: GroundingParams | None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> tuple[dict[str, PlanLegAction], list[str]]:
    """`junction_clear`'s default plan: the recede set in chi order, then the yield.

    (a) Grounding's "cost-ranked recede selection": chi orders
    `_junction_recede_candidates` (`maneuver_geometry.rank_recede_candidates`)
    -- the involved robots off the yield axis -- lowest cost first; every one
    of them gets a `reverse` leg, in that order (the STAGGERED fallback for
    the two-robot IB10 cross pair is this same ordering, never a
    simultaneous pair). The yield-axis robots then get the IDENTICAL
    derivation an ordinary `yield` decision gets (`_yield_default_actions`,
    via `_as_yield_decision`), listed AFTER every recede leg -- "recede
    before yield/cross" is a property of this ORDER, mirrored in
    `_plan_problems`' audit of a VLM-proposed plan.

    Falls back to plain `yield` over every involved robot -- "v1 behavior
    ... single yield or no-op" exactly as the M5 spec section states it,
    since `yield`'s own J1 filter (`_junction_same_axis_order`) already
    drops a cross-axis robot to no-op there -- when the geometry declares no
    recede precondition: no `junction_recede_offset_m` target, or no involved
    robot has a cross-axis declared arm.

    Args:
        working: The alias-resolved `junction_clear` decision.
        snapshot: Scene frame supplying every tracked robot and its position.
        positions: `{robot_id: (x, y)}` from `snapshot`.
        geometry: Declared scene geometry, or None (always the fallback).
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode.
        grounding_params: M3's derived-mode grounding parameters, or None.
        goal_references: Robot id -> current task node, as handed to the
            grounder (read only by the escort/park filter).

    Returns:
        `(actions, ordered)` covering every involved robot.
    """
    if geometry is None or geometry.junction_recede_offset_m is None:
        return _yield_default_actions(
            _as_yield_decision(working),
            snapshot,
            positions,
            geometry,
            static_obstacles,
            yield_feasibility_mode,
            grounding_params,
            goal_references,
        )
    candidates = _junction_recede_candidates(working, geometry)
    recede_params = grounding_params if grounding_params is not None else GroundingParams()
    ranked = rank_recede_candidates(snapshot, candidates, geometry, recede_params)
    if not ranked:
        return _yield_default_actions(
            _as_yield_decision(working),
            snapshot,
            positions,
            geometry,
            static_obstacles,
            yield_feasibility_mode,
            grounding_params,
            goal_references,
        )
    actions: dict[str, PlanLegAction] = {robot_id: "reverse" for robot_id in ranked}
    yield_robots = _junction_yield_axis_robots(working, geometry)
    yield_actions, yield_ordered = _yield_default_actions(
        _as_yield_decision(working, yield_robots),
        snapshot,
        positions,
        geometry,
        static_obstacles,
        yield_feasibility_mode,
        grounding_params,
        goal_references,
    )
    actions.update(yield_actions)
    return actions, [*ranked, *yield_ordered]


def _derive_default_plan(
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    *,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    priorities: Mapping[str, int] | None,
    grounding_params: GroundingParams | None = None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
) -> list[ProposedPlanLeg]:
    """M3's own scene-wide plan for `decision`: the repair target and fallback.

    Built only from the functions `ground_reasoner_result` already grounds a
    command with (`resolve_strategy_alias`, `resolve_yield_roles`,
    `resolve_robot_order`) -- never a re-implementation -- so a plan-less
    decision's `m3_default` plan always names the same yielder/order/action
    the legacy and derived templates would already have dispatched.

    Repair-semantics ruling 3 (2026-10-02, `docs/implementation_notes.md`):
    with `grounding_params.mode == "derived"`, a `yield` decision also runs
    the SAME backup-band / retreat-candidate / escort feasibility sweep
    `_ground_derived` runs (`prepare_retreat_selection`, then
    `derive_escort_distance` for the best-ranked candidate), and degrades to
    the identical `reroute`-the-yielder shape `_reroute_yielder` dispatches
    when that sweep fails -- never a re-implementation of that degradation
    either. `grounding_params=None` (or `mode != "derived"`) is the pre-ruling-3
    behaviour exactly (LEGACY mode has no band to model). Like `_ground_derived`
    called with no stage-2 `retreat_choice` (this engine accepts none), the
    best-ranked candidate (`selection.candidates[0]`) is the one checked; a
    specific stage-2 pick is not modelled here.

    Args:
        decision: A validated, congestion-detected decision.
        snapshot: Scene frame supplying every tracked robot and its position.
        geometry: Declared scene geometry, or None for the legacy fallback.
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode.
        priorities: M5's registry priorities, for `priority_override`.
        grounding_params: M3's derived-mode grounding parameters, or None for
            the legacy-only behaviour predating ruling 3.
        goal_references: Robot id -> current task node, as handed to the
            grounder (read only by the escort/park filter).

    Returns:
        A complete plan: every `snapshot` robot gets exactly one leg.
    """
    known_robot_ids = [state.robot_id for state in snapshot.robots]
    positions = {state.robot_id: (state.x, state.y) for state in snapshot.robots}
    alias = resolve_strategy_alias(decision, snapshot, geometry=geometry, priorities=priorities)
    working = alias.decision if alias is not None else decision
    actions: dict[str, PlanLegAction] = dict.fromkeys(known_robot_ids, "continue")
    ordered: list[str] = []

    if working.strategy == "yield":
        yield_actions, yield_ordered = _yield_default_actions(
            working,
            snapshot,
            positions,
            geometry,
            static_obstacles,
            yield_feasibility_mode,
            grounding_params,
            goal_references,
        )
        actions.update(yield_actions)
        ordered = yield_ordered
    elif working.strategy == "junction_clear":
        junction_actions, junction_ordered = _junction_clear_default_actions(
            working,
            snapshot,
            positions,
            geometry,
            static_obstacles,
            yield_feasibility_mode,
            grounding_params,
            goal_references,
        )
        actions.update(junction_actions)
        ordered = junction_ordered
    elif working.strategy == "reverse":
        order = resolve_robot_order(working)
        refused = (
            geometry is not None
            and any(
                _beyond_corridor_same_side(positions[a], positions[b], geometry)
                for a, b in combinations(order, 2)
                if a in positions and b in positions
            )
        ) or bool(
            _reverse_obstacle_refusal(order, snapshot, geometry, grounding_params, static_obstacles)
        )
        for robot_id in order:
            actions[robot_id] = "wait" if refused else "reverse"
        ordered = order
    elif working.strategy == "temporary_wait":
        order = resolve_robot_order(working)
        for robot_id in order:
            actions[robot_id] = "wait"
        ordered = order
    elif working.strategy == "reroute":
        order = resolve_robot_order(working)
        if order:
            actions[order[0]] = "reroute"
            # TODO(junction_clear, prereg-v2 design.md build-order step 5): a
            # `wait` leg has no scene-geometry feasibility check of its own
            # yet (same documented placeholder as `_plan_problems`'s "reroute/
            # wait/continue legs have no scene geometry check of their own" --
            # `docs/implementation_notes.md`). The loop-map reroute grounding
            # (build-order step 8) is the natural owner; not silently assumed
            # feasible, just not modelled here either.
            for robot_id in order[1:]:
                actions[robot_id] = "wait"
        ordered = order
    else:
        # `convoy`/`priority_override` with no unique alias mapping: the
        # legacy templates' non-spatial wait fan-out (`_ground_legacy`).
        order = resolve_robot_order(working)
        for robot_id in order:
            actions[robot_id] = "wait"
        ordered = order

    remaining = [rid for rid in known_robot_ids if rid not in ordered]
    return [ProposedPlanLeg(robot_id=rid, action=actions[rid]) for rid in [*ordered, *remaining]]


def _preferred_yielder(
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
) -> str | None:
    """The yielder M3's own feasibility candidate scan would pick, if any.

    Repair-semantics ruling 2 (2026-10-02, `docs/implementation_notes.md`):
    equal-cost repair candidates tie-break toward M3's derived plan,
    "including its yielder pick". For a 3+-robot compound defect (a
    room-infeasible decided yielder AND an independent crossing-order
    violation), `_derive_default_plan`'s own output has no yielder to
    compare against -- `_first_passer_refusal` collapses it to an all-wait
    fan-out, matching v1's own refusal there (see the OPEN CONTRACT
    QUESTION entry this ruling resolves). The candidate `_apply_yield_feasibility`
    itself would reground to (the first room-feasible robot in
    `robot_ids[1:]`, `"swap"` mode only) is still well-defined at that
    point, before the downstream multi-passer refusal discards it -- this
    exposes exactly that pick, independently of `_derive_default_plan`, so
    the repair search can prefer it without changing what `_derive_default_plan`
    itself returns.

    Args:
        decision: The decision the plan refines.
        snapshot: Scene frame supplying every robot's position.
        geometry: Declared scene geometry; None means the gate cannot run.
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode; only
            `"swap"` ever reassigns a yielder, so every other mode returns
            None (no preference -- matches the "yielder never reassigned"
            hard mode contract).

    Returns:
        The robot id M3's own gate would assign the yield role to, or None
        when the decision is not a yield, geometry is absent, the mode never
        reassigns, or a position is missing.
    """
    if decision.strategy != "yield" or geometry is None or yield_feasibility_mode != "swap":
        return None
    robot_ids = resolve_robot_order(decision)
    if len(robot_ids) < 2:
        return None
    positions = {state.robot_id: (state.x, state.y) for state in snapshot.robots}
    if any(robot_id not in positions for robot_id in robot_ids):
        return None
    result = _apply_yield_feasibility(
        robot_ids, positions, static_obstacles, geometry, yield_feasibility_mode
    )
    return result.robot_ids[0] if result.refusal_reason is None else None


def _edit_reason(
    op: Literal["swap", "reorder", "substitute"],
    idx: tuple[int, ...],
    before: Sequence[ProposedPlanLeg],
    problems_by_index: Mapping[int, str],
    extra: str,
    off_lane_holds: Sequence[str] = (),
    queued_crossers: Sequence[str] = (),
) -> str:
    if op == "substitute":
        (i,) = idx
        robot_id, action = before[i].robot_id, before[i].action
        if extra == "cross" and robot_id in queued_crossers:
            return (
                f"{QUEUED_CROSSER_PREFIX} {robot_id}: {action} substituted to cross; "
                f"dispatch holds {robot_id} in the yield's crossing order (goal across "
                "the corridor; the decision did not name it)"
            )
        if extra == "wait" and robot_id in off_lane_holds and action in ("cross", "continue"):
            # Keyed on the hold itself, not on which problem text the index
            # kept, so `plan_metrics` can separate these edits by prefix.
            return (
                f"{LANE_SCOPED_HOLD_PREFIX} {robot_id}: {action} substituted to wait; "
                f"dispatch holds {robot_id} outside the yield's lane conflict"
            )
        cause = problems_by_index.get(i)
        detail = f": {cause}" if cause else ""
        return (
            f"{before[i].robot_id}: {before[i].action} infeasible{detail}; "
            f"substituted to {extra} toward M3's derived plan"
        )
    i, j = idx
    cause = problems_by_index.get(i) or problems_by_index.get(j)
    detail = f": {cause}" if cause else ""
    if op == "swap":
        return (
            f"yield re-grounded{detail}; swapped roles {before[i].robot_id} "
            f"({before[i].action}) <-> {before[j].robot_id} ({before[j].action})"
        )
    return (
        f"reordered{detail}; {before[i].robot_id} and {before[j].robot_id} "
        "exchanged position"
    )


def _repair_plan(
    legs: list[ProposedPlanLeg],
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    default_by_robot: Mapping[str, PlanLegAction],
    max_edits: int,
    grounding_params: GroundingParams | None = None,
    extra_touchable: Sequence[str] = (),
    plan_yield_verdict: _PlanYieldVerdict | None = None,
    off_lane_holds: Sequence[str] = (),
    queued_crossers: Sequence[str] = (),
    priorities: Mapping[str, int] | None = None,
) -> tuple[list[ProposedPlanLeg] | None, list[PlanEdit]]:
    """Breadth-first minimal repair toward `default_by_robot`.

    Explores three operations over positions of the decision's own involved
    robots (`PlanEdit`'s docstring): `swap` (exchange which robot holds two
    fixed positions, generalizing the one-leg swap gate), `reorder` (exchange
    two whole legs' positions, for an ordering-only defect), and `substitute`
    toward M3's derived action for that robot. Breadth-first search over a
    bounded depth makes "fewest edits first" true by construction: every
    accepted plan found at a given depth is collected before any is returned,
    so a minimal-depth tie between several accepted candidates is broken by
    preference, not by discovery order alone (repair-semantics ruling 2,
    2026-10-02): a candidate whose `yield` leg matches `_preferred_yielder`
    (M3's own feasibility-gate pick, when the decision is a yield under
    `"swap"` mode) is preferred over one that does not; remaining ties break
    on a fixed, deterministic operation order (swaps, then reorders, then
    substitutions, each sorted by position -- see `_ops`'s docstring comment
    for why that order, not the reverse). This never widens the search past
    the minimal depth: a preferred-yielder candidate only wins over another
    candidate already accepted at the SAME depth.

    Args:
        legs: The VLM's plan after lenient completion (every snapshot robot
            covered); at least one leg fails `_plan_problems`.
        decision: The decision the plan proposes to refine.
        snapshot: Scene frame supplying every robot's position.
        geometry: Declared scene geometry.
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode; forwarded to
            `_plan_problems` so a `"refuse"`-mode infeasibility (which never
            accepts a reassigned yielder) cannot be "fixed" by a `swap`.
        default_by_robot: M3's own derived action per robot
            (`_derive_default_plan`), the repair's substitution target.
        max_edits: Inclusive bound on the number of edits tried.
        grounding_params: M3's derived-mode grounding parameters (the chi
            weights); forwarded to `_plan_problems` so the `junction_clear`
            recede-order audit searches toward the SAME chi order
            `ground_junction_clear_phases` will dispatch, not a default one.
        extra_touchable: Robots outside `decision.involved_robots` whose legs
            the repair may still edit: those the model named but the
            grounding view dropped (a declared parked robot), so a plan
            giving one a role is repaired to its default `continue`.
        plan_yield_verdict: The partner retry's verdict, forwarded to
            `_plan_problems`, so a `swap` onto the retried partner is the
            only yield re-assignment it accepts (A16(v)).
        off_lane_holds: Robots dispatch holds outside the yield's lane
            conflict (A21), forwarded to `_plan_problems`; a substitute of
            one's `cross`/`continue` leg to `wait` carries the
            `LANE_SCOPED_HOLD_PREFIX` reason.
        queued_crossers: Robots dispatch holds as added queued crossers,
            forwarded to `_plan_problems` and editable here; a substitute of
            one's leg to `cross` carries the `QUEUED_CROSSER_PREFIX` reason.
        priorities: M5's registry priorities, forwarded to `_plan_problems`
            for the yield back-out guard's alias resolution.

    Returns:
        `(repaired_legs, edits)` for the minimal repair found, or
        `(None, [])` when no accepted plan exists within `max_edits`.
    """
    preferred_yielder = _preferred_yielder(
        decision, snapshot, geometry, static_obstacles, yield_feasibility_mode
    )
    editable = {*decision.involved_robots, *extra_touchable}
    touchable = [i for i, leg in enumerate(legs) if leg.robot_id in editable]
    # An added queued crosser's role is fixed by dispatch, not by the model:
    # its leg is only ever substituted to `cross`, never swapped or reordered
    # into another robot's role (a swap would bench the named passer).
    substitutable = [
        i
        for i, leg in enumerate(legs)
        if leg.robot_id in editable or leg.robot_id in queued_crossers
    ]

    def _problems(state: Sequence[ProposedPlanLeg]) -> dict[int, str]:
        return dict(
            _plan_problems(
                state,
                decision,
                snapshot,
                geometry,
                static_obstacles,
                yield_feasibility_mode,
                grounding_params,
                plan_yield_verdict,
                off_lane_holds,
                queued_crossers,
                priorities=priorities,
            )
        )

    def _accepted(state: Sequence[ProposedPlanLeg]) -> bool:
        return _is_consistent(decision.strategy, state) and not _problems(state)

    def _ops(state: Sequence[ProposedPlanLeg]) -> list[tuple[str, tuple[int, ...], str]]:
        # Fixed, deterministic tie-break order: `reorder` (never changes who
        # holds which role) is tried before `swap` (a role re-assignment),
        # which is tried before `substitute` (can "bench" a robot to
        # wait/continue). `reorder` first means a pure ordering defect is
        # fixed by reordering, not by moving the yield role, whenever a
        # reorder can fix it alone -- `swap` only reassigns roles when
        # reordering cannot. Both are tried before `substitute`, which is a
        # degenerate, less useful repair at equal edit cost otherwise.
        #
        # A `swap` touching the `yield` role is never generated unless
        # `yield_feasibility_mode == "swap"`: `"off"` and `"refuse"` mean "the
        # yielder is never reassigned" as a hard mode contract (mirroring
        # `_apply_yield_feasibility`'s own mode gate), not just "no room-based
        # reassignment" -- an ordering-defect swap must not smuggle a yielder
        # change past that contract either.
        # A verdict naming dispatch's own yielder (the derived retry, which
        # already implies `"swap"`, or the legacy counterflow swap) is the one
        # yield re-assignment dispatch performs, so a swap onto it is allowed;
        # `_plan_problems` accepts no other yielder.
        ops: list[tuple[str, tuple[int, ...], str]] = []
        for i, j in combinations(touchable, 2):
            ops.append(("reorder", (i, j), ""))
        if yield_feasibility_mode == "swap" or (
            plan_yield_verdict is not None and plan_yield_verdict.yielder_id is not None
        ):
            for i, j in combinations(touchable, 2):
                if state[i].action != state[j].action:
                    ops.append(("swap", (i, j), ""))
        else:
            for i, j in combinations(touchable, 2):
                if state[i].action != state[j].action and "yield" not in (
                    state[i].action,
                    state[j].action,
                ):
                    ops.append(("swap", (i, j), ""))
        for i in substitutable:
            target = default_by_robot.get(state[i].robot_id)
            if target is not None and target != state[i].action:
                ops.append(("substitute", (i,), target))
        return ops

    def _apply(
        state: Sequence[ProposedPlanLeg], op: str, idx: tuple[int, ...], extra: str
    ) -> list[ProposedPlanLeg]:
        new_state = list(state)
        if op == "substitute":
            (i,) = idx
            new_state[i] = ProposedPlanLeg(robot_id=state[i].robot_id, action=extra)
        elif op == "swap":
            i, j = idx
            new_state[i] = ProposedPlanLeg(robot_id=state[j].robot_id, action=state[i].action)
            new_state[j] = ProposedPlanLeg(robot_id=state[i].robot_id, action=state[j].action)
        else:  # reorder
            i, j = idx
            new_state[i], new_state[j] = state[j], state[i]
        return new_state

    def _key(state: Sequence[ProposedPlanLeg]) -> tuple[tuple[str, str], ...]:
        return tuple((leg.robot_id, leg.action) for leg in state)

    def _matches_preferred_yielder(state: Sequence[ProposedPlanLeg]) -> bool:
        if preferred_yielder is None:
            return False
        yield_leg = next((leg for leg in state if leg.action == "yield"), None)
        return yield_leg is not None and yield_leg.robot_id == preferred_yielder

    frontier: list[tuple[list[ProposedPlanLeg], list[PlanEdit]]] = [(legs, [])]
    visited = {_key(legs)}
    for _depth in range(max_edits):
        next_frontier: list[tuple[list[ProposedPlanLeg], list[PlanEdit]]] = []
        accepted: list[tuple[list[ProposedPlanLeg], list[PlanEdit]]] = []
        for state, edits in frontier:
            problems_by_index = _problems(state)
            for op, idx, extra in _ops(state):
                candidate = _apply(state, op, idx, extra)
                key = _key(candidate)
                if key in visited:
                    continue
                visited.add(key)
                reason = _edit_reason(
                    op, idx, state, problems_by_index, extra, off_lane_holds, queued_crossers
                )
                robot_ids = tuple(sorted({state[i].robot_id for i in idx}))
                new_edits = [*edits, PlanEdit(op=op, robot_ids=robot_ids, reason=reason)]
                if _accepted(candidate):
                    accepted.append((candidate, new_edits))
                else:
                    next_frontier.append((candidate, new_edits))
        if accepted:
            # Equal-cost (same minimal depth) tie-break toward M3's own
            # feasibility-gate yielder pick (ruling 2); the first-found
            # candidate (fixed `_ops` enumeration order) wins when none
            # matches, preserving every pre-existing outcome.
            preferred = [
                candidate for candidate in accepted if _matches_preferred_yielder(candidate[0])
            ]
            return preferred[0] if preferred else accepted[0]
        frontier = next_frontier
        if not frontier:
            break
    return None, []


def _with_queued_cross_legs(
    legs: Sequence[ProposedPlanLeg], queued_crossers: Sequence[str]
) -> list[ProposedPlanLeg]:
    # M3's default plan with each added queued crosser as a `cross` leg,
    # listed after the plan's last role leg in crossing order, as dispatched.
    if not queued_crossers:
        return list(legs)
    kept = [leg for leg in legs if leg.robot_id not in queued_crossers]
    last_role = max(
        (i for i, leg in enumerate(kept) if leg.action != "continue"), default=-1
    )
    added = [ProposedPlanLeg(robot_id=rid, action="cross") for rid in queued_crossers]
    return [*kept[: last_role + 1], *added, *kept[last_role + 1 :]]


def verify_and_repair_plan(
    decision: CongestionDecision,
    snapshot: SnapshotFrame,
    *,
    geometry: SceneGeometry | None = None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    yield_feasibility_mode: YieldFeasibilityMode = "off",
    repair_params: PlanRepairParams | None = None,
    priorities: Mapping[str, int] | None = None,
    grounding_params: GroundingParams | None = None,
    goal_references: Mapping[str, tuple[float, float]] | None = None,
    hold_queued_crossers: bool = False,
    yield_counterflow_swap: bool = False,
) -> VerifiedPlan:
    """Audit, and if needed minimally repair, a decision's `proposed_plan`.

    Per-decision outcome (prereg-v2 (a0), "Verify/repair contract"):

    - Plan absent -> M3's own derived plan, provenance `m3_default`. For
      LEGACY-mode grounding (`grounding_params=None` or `mode != "derived"`)
      this has been verified to match `ground_reasoner_result`'s actual
      dispatched command exactly, over the full two-robot
      strategy/yielder/position/geometry/gate matrix
      (`TestDefaultPlanMatchesLegacyGrounding`) plus a 3-robot multi-passer
      matrix (`TestDefaultPlanMatchesLegacyThreeRobotMultiPasserMatrix`), both
      in `tests/unit/test_plan_verifier.py`.
      RESOLVED by repair-semantics ruling 3 (2026-10-02): with
      `grounding_params.mode == "derived"`, the DERIVED-mode backup-band /
      retreat-candidate sweep (`prepare_retreat_selection`, then
      `derive_escort_distance`) is also modelled
      (`_derived_yield_degrades_to_reroute`), so a feasible-by-the-legacy-check
      yield that DERIVED mode would actually reroute now defaults to that
      `reroute` too -- verified against `ground_reasoner_result`'s actual
      derived-mode dispatch, including the shipped `config/rag.yaml` values
      and a deliberately-impossible `backup_band_m`
      (`TestDefaultPlanMatchesDerivedGrounding`,
      `test_default_plan_does_not_model_derived_mode_band_infeasibility`,
      now flipped to assert parity). `grounding_params=None` keeps the
      pre-ruling-3 LEGACY-only behaviour exactly; a specific stage-2
      `retreat_choice` is still not modelled (this engine accepts none), so
      the check runs against the best-ranked candidate, matching
      `_ground_derived` with no stage-2 choice.
    - Plan present but naming a robot outside `snapshot` -> treated as
      unparseable, `m3_default`, reason logged (never reinterpreted as a
      partial plan).
    - Plan present, scene-wide complete (robots it omits are leniently
      completed with `continue`, logged in `plan_completed_legs`, not a
      repair), inconsistent with `decision.strategy` -> `m3_default`, reason
      logged. A plan whose own `yield` leg or crossing order contradicts the
      decision's own `yield_robot`/`crossing_order` (set at decision time) is
      also treated as inconsistent here -- a second, conflicting answer, not
      a partial one; picking one field over the other would be
      reinterpretation. This check runs once against the VLM's original
      plan, never inside the repair search, so repair remains free to
      reassign the yield role (the swap gate generalized).
    - Plan present, consistent, every leg feasible -> executed verbatim,
      `vlm_verbatim`.
    - Plan present, consistent, one or more legs infeasible -> the minimal
      repair (`_repair_plan`) toward M3's own derived plan, `repaired`, every
      edit logged with its reason.
    - Repair distance exceeds `repair_params.max_repair_edits` -> M3's own
      derived plan, `m3_default`, reason logged.

    Final-yielder parity (prereg-v3 A16(v), A17): in `resolve_yield_roles`'
    retry domain (footprint view, `"swap"`, derived params) a yield leg is
    also audited against the derived pipeline's final yielder
    (`_plan_yield_verdict`): after the grounding view's handover (heading,
    rear or node-handoff re-grounding) AND the partner retry. A plan naming
    the model's yielder when dispatch yields another robot is repaired by
    one `swap` onto that robot, never onto a robot dispatch would not pick;
    when the retry refuses the yield, the plan is `m3_default` with
    `plan unrepairable: <refusal>`. Outside that domain the derived
    backup/sweep/escort check and the view handover are still not modelled
    for a plan leg.

    Off-lane hold parity (prereg-v3 A21, A18 residual (1)): in the same
    domain, when dispatch executes a lane-scoped yield, the robots it holds
    outside the lane conflict (`YieldRoles.off_lane` of the same outcome
    the yielder verdict reads, `_plan_off_lane_holds`) must hold a `wait`
    leg. A `cross` or `continue` leg on one is repaired by one `substitute`
    to `wait` per robot, each edit reason starting `LANE_SCOPED_HOLD_PREFIX`;
    it composes with the yielder `swap` inside the one repair bound.

    In a two-robot head-on this reduces to the existing swap gate as a
    one-leg repair: the VLM's one `yield` leg on the infeasible robot and one
    `cross` leg on the feasible one are fixed by exactly one `swap` edit, and
    the result names the same yielder and order `_apply_yield_feasibility`'s
    `"swap"` mode would have chosen. Verified over the full two-robot
    strategy/yielder/position/geometry/gate matrix WITH the plan present
    (`TestPlanPresentTwoRobotMatchesLegacyGrounding`), not just absent: the
    executed legs match `ground_reasoner_result`'s actual dispatched command
    exactly in every one of those cells.

    `"off"` and `"refuse"` are a hard mode contract, not just "no room-based
    reassignment": the yielder is NEVER reassigned under either, even by a
    `swap` edit that would otherwise fix an unrelated ordering defect too
    (`_repair_plan`'s `_ops` excludes a yield-touching `swap` unless
    `yield_feasibility_mode == "swap"`, mirroring `_apply_yield_feasibility`'s
    own mode gate exactly).

    RESOLVED by repair-semantics rulings 1-2 (2026-10-02,
    `docs/implementation_notes.md`; plan PRESENT, 3+ robots only -- the
    two-robot and plan-absent guarantees above are unaffected and fully
    verified). `_first_passer_refusal`'s own comment records a deliberate v1
    design choice -- a bad crossing order is "refused rather than reordered,
    so the executed order is always the decided one" -- but ruling 1 confirms
    that reorder repairs MAY resolve a 3+-robot plan-PRESENT scene v1's
    refuse-only ordering policy would abandon: that capability is this
    contract's purpose, and v1's plan-ABSENT behaviour is untouched. For the
    two cells of that sweep that are genuine yielder reassignments (not pure
    reorders), ruling 2 settles which robot wins a same-depth tie: toward
    `_apply_yield_feasibility`'s own candidate-scan pick (`_preferred_yielder`),
    not the first candidate the BFS's fixed enumeration order happens to find.
    Current, pinned behaviour: `TestRepairCanResolveWhatLegacyRefuses`,
    `TestTieBreakPrefersFeasibilityGateYielder`,
    `TestPlanPresentThreeRobotMultiPasserMatrix`.

    Args:
        decision: A validated, congestion-detected decision.
        snapshot: Scene frame supplying every tracked robot and its position.
        geometry: Declared scene geometry, or None for the legacy fallback
            (several feasibility checks are then a no-op, matching the
            legacy gate's behaviour without a declared scene).
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode used to
            derive M3's own plan and audit `yield` legs.
        repair_params: The repair-distance bound; None uses the placeholder
            default.
        priorities: M5's registry priorities, for a `priority_override`
            decision's default plan.
        grounding_params: M3's derived-mode grounding parameters (ruling 3);
            None keeps the default plan LEGACY-only, as before this ruling.
        goal_references: Robot id -> current task node, for the node-handoff
            rule of `grounding_params.dynamic_scene_arms`.
        hold_queued_crossers: As `ground_reasoner_result`'s (legacy mode
            only). The robots dispatch adds (`queued_crosser_outcome`) get
            `cross` in M3's default plan, and a plan leg giving one anything
            else is a problem the repair substitutes to `cross`, each edit
            reason starting `QUEUED_CROSSER_PREFIX` (the A21 off-lane hold
            precedent). So such a plan is `repaired`, never `vlm_verbatim`,
            and an absent plan's `m3_default` legs match the dispatch. False
            (the default) keeps every verdict unchanged.
        yield_counterflow_swap: As `ground_reasoner_result`'s (legacy mode
            only). When dispatch hands the yield to another robot
            (`counterflow_yield_outcome`), M3's default plan yields that
            robot and a `yield` leg on any other robot is a problem whose
            repair is one `swap` onto it (reason `yield re-grounded:
            counterflow: ...`), allowed whatever the room gate mode; when
            dispatch refuses the yield, the default plan is the refusal's
            waits and a plan with a yield leg is `plan unrepairable`. False
            (the default) keeps every verdict unchanged.

    The default plan, every feasibility check and the repair run through the
    same grounding view `ground_reasoner_result` grounds the decision
    through (`reasoning.rag.grounding_view.resolve_grounding_view`), so they
    see the roles and geometry the dispatched command is built from. The
    two consistency checks (`_is_consistent`,
    `_plan_disagrees_with_decision_fields`) still compare the plan with the
    model's OWN decision: a role M3 changed afterwards (a parked robot
    dropped, a node-handoff or rear re-grounding) is M3's doing, not a
    self-contradiction, so it shows up as a repair edit or as
    `dispatch_matches_plan=False`, never as `inconsistent`. The view is
    resolved on the decision as given: a `convoy` or `priority_override`
    decision is aliased later, inside the default-plan derivation, so its
    aliased yield is audited on the declared geometry.

    Returns:
        The verified (or repaired, or defaulted) plan.

    Raises:
        CommandGroundingError: If the decision reports no congestion.
    """
    if not decision.congestion_detected:
        raise CommandGroundingError("cannot verify a plan for a non-congestion decision")
    model_decision = decision
    view = resolve_grounding_view(decision, snapshot, geometry, grounding_params, goal_references)
    decision = view.decision
    geometry = view.geometry
    repair_params = repair_params or PlanRepairParams()
    known_robot_ids = [state.robot_id for state in snapshot.robots]
    if view.refusal_reason is not None:
        # The view refused the yield (A14(iii)): the command is the refusal's
        # wait fan-out, and no yield leg can be audited on the declared
        # fallback geometry, so a plan naming one is unrepairable.
        waiting = resolve_robot_order(decision)
        default_legs = [
            ProposedPlanLeg(robot_id=rid, action="wait" if rid in waiting else "continue")
            for rid in [*waiting, *(r for r in known_robot_ids if r not in waiting)]
        ]
    else:
        default_legs = _derive_default_plan(
            decision,
            snapshot,
            geometry=geometry,
            static_obstacles=static_obstacles,
            yield_feasibility_mode=yield_feasibility_mode,
            priorities=priorities,
            grounding_params=grounding_params,
            goal_references=goal_references,
        )
    legacy_mode = grounding_params is None or grounding_params.mode == "legacy"
    # Grounding resolves the counterflow swap and the queued robots on the
    # alias-resolved yield, the swap first.
    working = decision
    counterflow_verdict: _PlanYieldVerdict | None = None
    if yield_counterflow_swap and view.refusal_reason is None and legacy_mode:
        alias = resolve_strategy_alias(decision, snapshot, geometry=geometry, priorities=priorities)
        working = alias.decision if alias is not None else decision
        counterflow = counterflow_yield_outcome(
            working,
            snapshot,
            geometry,
            static_obstacles,
            yield_feasibility_mode,
            hold_queued_crossers=hold_queued_crossers,
        )
        if counterflow.decision is not None:
            working = counterflow.decision
            default_legs = _derive_default_plan(
                working,
                snapshot,
                geometry=geometry,
                static_obstacles=static_obstacles,
                yield_feasibility_mode=yield_feasibility_mode,
                priorities=priorities,
                grounding_params=grounding_params,
                goal_references=goal_references,
            )
            assert counterflow.regrounded_reason is not None
            counterflow_verdict = _PlanYieldVerdict(
                yielder_id=working.yield_robot,
                reason=counterflow.regrounded_reason.removeprefix("yield re-grounded: "),
            )
        elif counterflow.refusal_reason is not None:
            waiting = resolve_robot_order(working)
            default_legs = [
                ProposedPlanLeg(robot_id=rid, action="wait" if rid in waiting else "continue")
                for rid in [*waiting, *(r for r in known_robot_ids if r not in waiting)]
            ]
            counterflow_verdict = _PlanYieldVerdict(
                yielder_id=None, reason=counterflow.refusal_reason
            )
    queued_crossers: tuple[str, ...] = ()
    if (
        hold_queued_crossers
        and view.refusal_reason is None
        and legacy_mode
        and (counterflow_verdict is None or counterflow_verdict.yielder_id is not None)
    ):
        if working is decision:
            alias = resolve_strategy_alias(
                decision, snapshot, geometry=geometry, priorities=priorities
            )
            working = alias.decision if alias is not None else decision
        queued_crossers = queued_crosser_outcome(
            working,
            snapshot,
            geometry,
            static_obstacles,
            yield_feasibility_mode,
        ).added
        default_legs = _with_queued_cross_legs(default_legs, queued_crossers)

    if decision.proposed_plan is None:
        return VerifiedPlan(
            legs=default_legs,
            provenance="m3_default",
            rejection_reason="plan absent",
            rejection_stage="absent",
        )

    named_ids = {leg.robot_id for leg in decision.proposed_plan}
    unknown = sorted(named_ids - set(known_robot_ids))
    if unknown:
        return VerifiedPlan(
            legs=default_legs,
            provenance="m3_default",
            rejection_reason=f"plan unparseable: unknown robot_id(s) {unknown!r}",
            rejection_stage="unknown_robot",
        )

    completed = [rid for rid in known_robot_ids if rid not in named_ids]
    legs: list[ProposedPlanLeg] = [
        *decision.proposed_plan,
        *(ProposedPlanLeg(robot_id=rid, action="continue") for rid in completed),
    ]

    field_disagreement = _plan_disagrees_with_decision_fields(model_decision, legs)
    if not _is_consistent(model_decision.strategy, legs) or field_disagreement is not None:
        reason = field_disagreement or (
            f"plan inconsistent: strategy {model_decision.strategy!r} is not refined by "
            f"actions {[leg.action for leg in model_decision.proposed_plan or []]!r}"
        )
        return VerifiedPlan(
            legs=default_legs,
            provenance="m3_default",
            plan_completed_legs=completed,
            rejection_reason=reason,
            rejection_stage="inconsistent",
        )

    if view.refusal_reason is not None:
        return VerifiedPlan(
            legs=default_legs,
            provenance="m3_default",
            plan_completed_legs=completed,
            rejection_reason=f"plan unrepairable: {view.refusal_reason}",
            rejection_stage="repair_bound_exceeded",
        )

    dispatched = _plan_dispatch_outcome(
        view,
        snapshot,
        static_obstacles=static_obstacles,
        yield_feasibility_mode=yield_feasibility_mode,
        priorities=priorities,
        grounding_params=grounding_params,
        goal_references=goal_references,
    )
    plan_yield_verdict = _plan_yield_verdict(view, model_decision, dispatched)
    if plan_yield_verdict is None:
        # Legacy counterflow swap or refusal: the yielder dispatch executes.
        plan_yield_verdict = counterflow_verdict
    off_lane_holds = _plan_off_lane_holds(dispatched)
    if not _plan_problems(
        legs,
        decision,
        snapshot,
        geometry,
        static_obstacles,
        yield_feasibility_mode,
        grounding_params,
        plan_yield_verdict,
        off_lane_holds,
        queued_crossers,
        priorities=priorities,
    ):
        return VerifiedPlan(legs=legs, provenance="vlm_verbatim", plan_completed_legs=completed)

    default_by_robot = {leg.robot_id: leg.action for leg in default_legs}
    repaired, edits = _repair_plan(
        legs,
        decision,
        snapshot,
        geometry,
        static_obstacles,
        yield_feasibility_mode,
        default_by_robot,
        repair_params.max_repair_edits,
        grounding_params,
        extra_touchable=[
            rid for rid in model_decision.involved_robots if rid not in decision.involved_robots
        ],
        plan_yield_verdict=plan_yield_verdict,
        off_lane_holds=off_lane_holds,
        queued_crossers=queued_crossers,
        priorities=priorities,
    )
    if repaired is None:
        # As the view refusal above: a retry refusal or a reroute reports its
        # true reason.
        reason = (
            f"plan unrepairable: {plan_yield_verdict.reason}"
            if plan_yield_verdict is not None and plan_yield_verdict.yielder_id is None
            else f"repair distance exceeds bound {repair_params.max_repair_edits}"
        )
        return VerifiedPlan(
            legs=default_legs,
            provenance="m3_default",
            plan_completed_legs=completed,
            rejection_reason=reason,
            rejection_stage="repair_bound_exceeded",
        )
    return VerifiedPlan(
        legs=repaired, provenance="repaired", edits=edits, plan_completed_legs=completed
    )


def project_dispatched_legs(
    command: dict[str, Any], known_robot_ids: Sequence[str]
) -> dict[str, str]:
    """Project an actually-dispatched grounded command onto the (a0) leg vocabulary.

    `verify_and_repair_plan` is a standalone audit: in two-robot head-ons its
    output is verified to match `ground_reasoner_result`'s real dispatch
    exactly, but for a 3+-robot plan-PRESENT scene (repair-semantics ruling 1)
    and for a plan-present yield under DERIVED mode's backup-band sweep (which
    `_plan_problems` models only inside the A16(v) partner-retry domain,
    `_plan_yield_verdict`), the executed command CAN legitimately
    differ from `VerifiedPlan.legs` -- the engine measures what the VLM
    proposed, it does not drive what M4 receives. This function makes that
    comparison possible rather than silently assumed away: it projects the
    actually-dispatched command back onto the SAME per-robot action
    vocabulary, so a caller (`InProcessPipeline`) can record whether the
    tracked plan's legs are what actually went out.

    A `temporary_wait` action is a `cross` leg exactly when the command also
    contains a `yield` (M4's ordered-release convention for a suppressed
    passer; both `_ground_legacy` and `_ground_derived` use it); otherwise it
    is a genuine `wait`. The one exception is a wait substituted for the
    decided strategy (`requested_strategy` set): a lane-scoped yield's
    off-lane hold (`YieldRoles.off_lane`) is a `wait` beside the yield. A
    robot the command names no action for gets `continue` (the plan's own
    scene-wide completion convention).

    Args:
        command: A grounded, schema-valid coordination command.
        known_robot_ids: Every tracked robot in the scene.

    Returns:
        `{robot_id: action}` in the (a0) `PlanLegAction` vocabulary, one
        entry per `known_robot_ids`.
    """
    acted = {action["robot_id"]: action["action"] for action in command.get("actions", [])}
    substituted = {
        action["robot_id"]
        for action in command.get("actions", [])
        if (action.get("parameters") or {}).get("requested_strategy") is not None
    }
    has_yield = any(action == "yield" for action in acted.values())
    projected: dict[str, str] = {}
    for robot_id in known_robot_ids:
        action = acted.get(robot_id, "continue")
        if action == "temporary_wait":
            cross = has_yield and robot_id not in substituted
            projected[robot_id] = "cross" if cross else "wait"
        else:
            projected[robot_id] = action
    return projected


def plan_matches_dispatch(
    plan_legs: Sequence[ProposedPlanLeg],
    command: dict[str, Any],
    known_robot_ids: Sequence[str],
) -> bool:
    """Whether a tracked plan's legs are the SAME actions the command actually dispatches.

    Per-robot action equality only (not execution order): the plan-stability
    and provenance metrics are about which maneuver each robot was assigned,
    and order-only divergences are the documented ruling-1 reorder case,
    already a known, accepted gap -- this flag is about the stronger failure
    mode, a robot's recorded leg action being one nobody actually commanded.

    Args:
        plan_legs: The accepted plan's legs (`TrackedPlan.as_proposed_plan()`
            or `VerifiedPlan.legs`).
        command: The actually-dispatched grounded command.
        known_robot_ids: Every tracked robot in the scene.

    Returns:
        True when every robot's projected dispatched action equals its plan
        leg's action.
    """
    dispatched = project_dispatched_legs(command, known_robot_ids)
    plan_by_robot = {leg.robot_id: leg.action for leg in plan_legs}
    return dispatched == plan_by_robot


class JunctionDispatchMatch(BaseModel):
    """Order-aware comparison of a tracked plan against a `junction_clear` phase sequence."""

    model_config = ConfigDict(frozen=True)

    # Every robot's reconstructed dispatched action equals its plan leg's
    # action AND the plan's recede order is the dispatched recede order or
    # within its χ-epsilon equivalence class.
    matches: bool
    # True exactly when the plan's recede order differs from the dispatched
    # (χ) order but is within `GroundingParams.junction_recede_order_epsilon`
    # (the χ-epsilon verbatim rule): the verified plan and the dispatch
    # diverge inside the defined equivalence class, recorded, never hidden.
    order_equivalent: bool = False


def plan_recede_order(plan_legs: Sequence[ProposedPlanLeg]) -> list[str]:
    """A plan's recede order: its `reverse` legs' robots, in leg-list order.

    The same reading `junction_clear_dispatch_match` compares against the
    dispatched recede phases, exposed for the R3.3 dispatch path
    (`plan_dispatch_order_source: model_when_verified`), which hands it to
    `ground_junction_clear_phases(recede_order=...)` for a `vlm_verbatim`
    plan -- whose `reverse` legs are then exactly the structural recede set
    (`_plan_problems` flags any other membership).

    Args:
        plan_legs: A verified plan's legs.

    Returns:
        The robots holding a `reverse` leg, in list order.
    """
    return [leg.robot_id for leg in plan_legs if leg.action == "reverse"]


def _dispatched_recede_order(plan: JunctionClearPhasePlan) -> list[str]:
    order: list[str] = []
    for phase in plan.phases:
        for action in phase.command.get("actions", []):
            if action["action"] == "reverse" and action["robot_id"] not in order:
                if action["robot_id"] not in phase.held_robot_ids:
                    order.append(action["robot_id"])
    return order


def junction_clear_dispatch_match(
    plan_legs: Sequence[ProposedPlanLeg],
    plan: JunctionClearPhasePlan,
    known_robot_ids: Sequence[str],
    *,
    snapshot: SnapshotFrame,
    geometry: SceneGeometry,
    params: GroundingParams,
) -> JunctionDispatchMatch:
    """`plan_matches_dispatch`'s order-aware analogue for a `junction_clear` sequence.

    A SINGLE dispatched command cannot be compared against the tracked
    plan's full sequence for this strategy the way `plan_matches_dispatch`
    compares an ordinary decision's one command: `junction_clear` phases
    across SEVERAL commands, each addressing every involved robot but only
    ACTING on some of them (`JunctionClearPhase.held_robot_ids` for the
    rest). This reconstructs the per-robot action the WHOLE sequence
    dispatches -- each robot's action from whichever phase actually acts on
    it, every phase's held robots excluded from its own contribution -- and
    compares that reconstruction to the tracked plan.

    Order-aware since the χ-epsilon verbatim rule (RULED 2026-10-03): the
    plan's `reverse` legs, in list order, are also compared with the order
    the recede phases dispatch them in. With `plan`'s phases in χ order (the
    inherited dispatch), a verified plan whose recede order differs within
    epsilon is still a match, flagged `order_equivalent`; a difference
    beyond epsilon is not a match (freeze-blocker 1 stays closed). Passed
    model-ordered phases (R3.3, `plan_dispatch_order_source:
    model_when_verified`), the comparison is against that order instead;
    the caller then takes `order_equivalent` from the χ-ordered comparison.

    Args:
        plan_legs: The accepted plan's legs.
        plan: The full precomputed phase sequence
            (`ground_junction_clear_phases`'s output).
        known_robot_ids: Every tracked robot in the scene.
        snapshot: The snapshot the phases were grounded from (χ is ranked
            on it).
        geometry: Declared scene geometry the phases were grounded under.
        params: Grounding parameters (χ weights and the epsilon).

    Returns:
        The match and the order-equivalence flag.
    """
    dispatched: dict[str, str] = dict.fromkeys(known_robot_ids, "continue")
    for phase in plan.phases:
        held = set(phase.held_robot_ids)
        # A phase only contributes for a robot it actually addresses (step-7a
        # fix: the trailing "release" phase addresses only the held-over
        # robots, never the already-released lead -- without this guard, the
        # lead's `project_dispatched_legs` default of "continue" for a robot
        # the command never names would overwrite its REAL action from an
        # earlier phase purely because it is also not `held` here).
        acted_robot_ids = {action["robot_id"] for action in phase.command.get("actions", [])}
        for robot_id, action in project_dispatched_legs(phase.command, known_robot_ids).items():
            if robot_id not in held and robot_id in acted_robot_ids:
                dispatched[robot_id] = action
    plan_by_robot = {leg.robot_id: leg.action for leg in plan_legs}
    actions_match = dispatched == plan_by_robot
    plan_order = plan_recede_order(plan_legs)
    dispatched_order = _dispatched_recede_order(plan)
    if plan_order == dispatched_order:
        return JunctionDispatchMatch(matches=actions_match)
    if recede_orders_equivalent(snapshot, plan_order, dispatched_order, geometry, params):
        return JunctionDispatchMatch(matches=actions_match, order_equivalent=True)
    return JunctionDispatchMatch(matches=False)


# Verifier-candidate-options condition (prereg-v2 rev 6 apparatus, round-3
# "constraints-in-prompt" recipe; 2026-10-04). The actions offered, in plan
# vocabulary order. `continue` is never listed: it is the "not part of the
# resolution" leg every robot may take, already stated by the plan grammar.
_CANDIDATE_OPTION_ACTIONS: tuple[PlanLegAction, ...] = (
    "yield",
    "reverse",
    "cross",
    "wait",
    "reroute",
)
_ARM_NAMES: dict[tuple[str, int], str] = {
    ("x", 1): "east arm",
    ("x", -1): "west arm",
    ("y", 1): "north arm",
    ("y", -1): "south arm",
}


def _nearest_partner(snapshot: SnapshotFrame, robot_id: str) -> str | None:
    state = snapshot.find_robot(robot_id)
    if state is None:
        return None
    others = [s for s in snapshot.robots if s.robot_id != robot_id]
    if not others:
        return None
    return min(
        others, key=lambda s: (math.hypot(s.x - state.x, s.y - state.y), s.robot_id)
    ).robot_id


def _probe_decision(
    strategy: str, involved: list[str], yield_robot: str | None = None
) -> CongestionDecision:
    return CongestionDecision(
        congestion_detected=True,
        type="deadlock",
        involved_robots=involved,
        root_cause="candidate-option probe",
        strategy=strategy,
        justification="candidate-option probe",
        yield_robot=yield_robot,
    )


def _probe_flags(
    decision: CongestionDecision,
    assigned: Mapping[str, PlanLegAction],
    snapshot: SnapshotFrame,
    robot_ids: Sequence[str],
    *,
    geometry: SceneGeometry | None,
    static_obstacles: Sequence[StaticObstacleInput],
    yield_feasibility_mode: YieldFeasibilityMode,
    grounding_params: GroundingParams | None,
) -> set[str]:
    # Lists the assigned legs first, in the given order, then every other
    # snapshot robot as `continue` -- the scene-wide shape the audit expects.
    known = [state.robot_id for state in snapshot.robots]
    order = [*assigned, *(rid for rid in known if rid not in assigned)]
    legs = [ProposedPlanLeg(robot_id=rid, action=assigned.get(rid, "continue")) for rid in order]
    problems = _plan_problems(
        legs,
        decision,
        snapshot,
        geometry,
        static_obstacles,
        yield_feasibility_mode,
        grounding_params,
    )
    flagged = {legs[index].robot_id for index, _ in problems}
    return flagged & set(robot_ids)


def derive_candidate_options(
    snapshot: SnapshotFrame,
    *,
    geometry: SceneGeometry | None = None,
    static_obstacles: Sequence[StaticObstacleInput] = (),
    yield_feasibility_mode: YieldFeasibilityMode = "off",
    grounding_params: GroundingParams | None = None,
) -> dict[str, list[tuple[PlanLegAction, str | None]]]:
    """Per-robot plan actions the verifier's own audit accepts in this scene.

    Never a hand-written option list: every (robot, action) pair is decided by
    running `_plan_problems` -- the exact leg audit `verify_and_repair_plan`
    applies -- on a probe plan, and offered iff the audit flags nothing on
    that robot's leg. The audit is strategy-conditioned (it takes a decision),
    so each action is probed under ONE registered context (open design item,
    `docs/reports/2026-10-04-visual-apparatus.md`):

    - `yield`: strategy `yield`, involved = [robot, nearest other robot],
      yield_robot = robot, legs [robot: yield, partner: cross] (room/obstacle
      gate per `yield_feasibility_mode`, corridor same-side refusal).
    - `reverse`: when the scene declares junction arms and the all-robot
      `junction_clear` recede set is non-empty, strategy `junction_clear`
      over every robot with legs [robot: reverse] (only structural recede
      candidates pass -- the axis-mirror recede set is never offered);
      otherwise strategy `reverse`, involved = [robot, nearest], both
      reversing (corridor same-side refusal).
    - `cross`: offered iff some other robot's yield probe, with this robot as
      its crosser, flags neither leg (the cross leg needs a releasing yield).
    - `wait`, `reroute`: strategies `temporary_wait` / `reroute` with
      [robot: wait|reroute, partner: wait]; the audit has no geometry check
      for either today, so both are offered whenever the probe passes.

    Args:
        snapshot: The scene the decision will be made on.
        geometry: Declared scene geometry; without it most checks are no-ops
            (same as the audit itself).
        static_obstacles: Fixed obstacles of the running scenario.
        yield_feasibility_mode: The yield feasibility gate mode the audit runs.
        grounding_params: M3's derived-mode params (chi weights).

    Returns:
        Robot id -> `(action, detail)` pairs in vocabulary order; `detail` is
        the declared arm (e.g. `"south arm"`) for a `reverse`, else None.
        Every snapshot robot is a key, possibly with an empty list.
    """
    audit = {
        "geometry": geometry,
        "static_obstacles": static_obstacles,
        "yield_feasibility_mode": yield_feasibility_mode,
        "grounding_params": grounding_params,
    }
    known = [state.robot_id for state in snapshot.robots]
    junction_context = (
        geometry is not None
        and bool(geometry.arms)
        and bool(_junction_recede_candidates(_probe_decision("junction_clear", known), geometry))
    )
    yield_ok: dict[tuple[str, str], tuple[bool, bool]] = {}
    for yielder in known:
        for crosser in known:
            if crosser == yielder:
                continue
            flagged = _probe_flags(
                _probe_decision("yield", [yielder, crosser], yielder),
                {yielder: "yield", crosser: "cross"},
                snapshot,
                [yielder, crosser],
                **audit,
            )
            yield_ok[(yielder, crosser)] = (yielder not in flagged, crosser not in flagged)

    options: dict[str, list[tuple[PlanLegAction, str | None]]] = {}
    for robot_id in known:
        partner = _nearest_partner(snapshot, robot_id)
        accepted: list[tuple[PlanLegAction, str | None]] = []
        for action in _CANDIDATE_OPTION_ACTIONS:
            detail: str | None = None
            if action == "yield":
                ok = partner is not None and yield_ok[(robot_id, partner)][0]
            elif action == "cross":
                ok = any(
                    both[0] and both[1]
                    for (yielder, crosser), both in yield_ok.items()
                    if crosser == robot_id
                )
            elif action == "reverse":
                if junction_context:
                    ok = robot_id not in _probe_flags(
                        _probe_decision("junction_clear", known),
                        {robot_id: "reverse"},
                        snapshot,
                        [robot_id],
                        **audit,
                    )
                else:
                    involved = [robot_id] if partner is None else [robot_id, partner]
                    ok = robot_id not in _probe_flags(
                        _probe_decision("reverse", involved),
                        dict.fromkeys(involved, "reverse"),
                        snapshot,
                        [robot_id],
                        **audit,
                    )
                arm = (geometry.arms or {}).get(robot_id) if geometry is not None else None
                if arm is not None:
                    detail = _ARM_NAMES.get((arm.axis, arm.side))
            else:
                strategy = "temporary_wait" if action == "wait" else "reroute"
                involved = [robot_id] if partner is None else [robot_id, partner]
                assigned: dict[str, PlanLegAction] = {robot_id: action}
                if partner is not None:
                    assigned[partner] = "wait"
                ok = robot_id not in _probe_flags(
                    _probe_decision(strategy, involved), assigned, snapshot, [robot_id], **audit
                )
            if ok:
                accepted.append((action, detail))
        options[robot_id] = accepted
    return options
