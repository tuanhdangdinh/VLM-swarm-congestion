"""Offline replay of recorded derived yields with the yield back-out obstacle guard off and on.

Report: docs/reports/2026-11-19-yield-backout-obstacle-guard.md. Read-only on
the bundles; no VM, no API call. A re-grounding-only sibling of
`escort_obstacle_replay.py`: no M4 or ground-truth record is read.

For every decision artifact of each bundle given whose decided strategy is
`yield`, `convoy` or `priority_override`, whose grounding mode is derived and
whose dispatched command carries a `yield` action, the stored decision is
re-grounded through `ground_reasoner_result` on this tree with the artifact's
own grounding params, the bundle's scenario geometry and static obstacles,
the stored stage-2 label and the snapshot goals: guard off (must reproduce
the live yield action, M5's additions aside) and guard on (the verdict).

Usage (repo root):
    PYTHONPATH=.:ros2_ws/src/swarm_orchestrator:ros2_ws/src/swarm_execution \\
        python scripts/yield_backout_obstacle_replay.py <bundle_dir> [...]

Prints one tab-separated row per replayed yield.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml
from swarm_orchestrator.models import load_config

from reasoning.rag.command_grounder import ground_reasoner_result
from reasoning.rag.maneuver_geometry import GroundingParams
from reasoning.vlm.models import (
    CongestionDecision,
    ReasonerDiagnostics,
    ReasonerResult,
    RetreatChoiceDecision,
    RobotStateInput,
    SnapshotFrame,
)

# Added by M5 or the post-passes after grounding.
_IGNORED = {"plan_id", "fresh_latch_fast_fail"}
_STRATEGIES = ("yield", "convoy", "priority_override")


def _frame(scene: dict[str, Any]) -> SnapshotFrame:
    return SnapshotFrame(
        stamp=scene["stamp"],
        robots=[
            RobotStateInput(
                robot_id=r["robot_id"],
                x=r["x"],
                y=r["y"],
                theta=r["theta"],
                status=r["status"],
                goal=None if r.get("goal") is None else tuple(r["goal"]),
            )
            for r in scene["robots"]
        ],
    )


def _yield(command: dict[str, Any] | None) -> dict[str, Any] | None:
    return next(
        (a for a in (command or {}).get("actions", []) if a.get("action") == "yield"), None
    )


def _stripped(parameters: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in parameters.items() if k not in _IGNORED}


def _reground(artifact: dict[str, Any], config: Any, params: GroundingParams) -> dict[str, Any]:
    frame = _frame(artifact["scene"])
    label = (artifact.get("stage2") or {}).get("grounded_label")
    diag = ReasonerDiagnostics(request_id="r", backend_id="mock", attempts=1, parse_status="valid")
    result = ReasonerResult(
        request_id="r",
        decision=CongestionDecision.model_validate(artifact["decision"]),
        raw_text="{}",
        diagnostics=diag,
    )
    return ground_reasoner_result(
        result,
        robot_positions={s.robot_id: (s.x, s.y) for s in frame.robots},
        geometry=config.scenario_geometry,
        static_obstacles=config.static_obstacles,
        yield_feasibility_mode=artifact.get("grounding_yield_feasibility")
        or config.grounding_yield_feasibility,
        snapshot=frame,
        params=params,
        retreat_choice=(
            None
            if label is None
            else RetreatChoiceDecision(retreat_choice=label, justification="replay")
        ),
        goal_references={s.robot_id: s.goal for s in frame.robots if s.goal is not None},
    )


def replay(bundle: Path) -> list[str]:
    """One row per replayed derived yield in `bundle`.

    Args:
        bundle: A run bundle with `orchestrator.overlaid.yaml` and `decisions/`.

    Returns:
        Tab-separated rows: bundle, request id, yielder, backup, repro, verdict.
    """
    config = load_config(yaml.safe_load((bundle / "orchestrator.overlaid.yaml").read_text()))
    if not config.static_obstacles or config.scenario_geometry is None:
        return []
    rows: list[str] = []
    for path in sorted((bundle / "decisions").glob("*.json")):
        if path.name.startswith("tasks_"):
            continue
        artifact = json.loads(path.read_text())
        live = _yield(artifact.get("dispatched_command"))
        decision = artifact.get("decision") or {}
        source = (artifact.get("grounding_params_source") or {}).get("params")
        if (
            live is None
            or source is None
            or decision.get("strategy") not in _STRATEGIES
            or artifact.get("grounding_mode") != "derived"
        ):
            continue
        params = GroundingParams(**source)
        if params.mode != "derived":
            continue
        try:
            off = _reground(artifact, config, params)
            on = _reground(
                artifact, config, params.model_copy(update={"yield_backout_obstacle_guard": True})
            )
        except Exception as exc:  # noqa: BLE001 -- a replay row, not a crash
            rows.append(f"{bundle.name}\t{artifact['request_id'][:8]}\tERROR {exc!r}")
            continue
        off_yield = _yield(off)
        repro = (
            "reproduced"
            if off_yield is not None
            and _stripped(off_yield["parameters"]) == _stripped(live["parameters"])
            else "DIFFERS"
        )
        if on == off:
            verdict = "unchanged"
        else:
            tags = [t for t in on.get("degradations", []) if "backout_hits_obstacle" in t]
            verdict = "refused: " + (tags[0] if tags else json.dumps(on.get("degradations")))
        rows.append(
            "\t".join(
                [
                    bundle.name,
                    artifact["request_id"][:8],
                    live["robot_id"],
                    f"backup={live['parameters'].get('backup_distance_m')}",
                    repro,
                    verdict,
                ]
            )
        )
    return rows


def main() -> None:
    """Entry point."""
    for bundle in sys.argv[1:]:
        path = Path(bundle)
        if not (path / "orchestrator.overlaid.yaml").is_file():
            continue
        for row in replay(path):
            print(row)


if __name__ == "__main__":
    main()
