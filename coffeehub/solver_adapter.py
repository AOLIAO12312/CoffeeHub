"""Rank whole-gap replacements using the scheduling solver."""
from __future__ import annotations

from datetime import date
import logging
from typing import Any

from . import config
from .solver import (
    Employee, Interval, InvalidSolveRequest, LinearBound, ObjectiveSpec, SolveRequest, SolverExecutionError,
    solve_alternatives,
)


logger = logging.getLogger(__name__)


def _weighted_assignment(employee_id: str, factor: int) -> dict:
    return {
        "metric": "scale", "factor": factor,
        "expression": {"metric": "assignment", "employee_id": employee_id, "interval": [0, 1]},
    }


def rank_single_gap(eligible: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Propose distinct employees who can each cover the entire gap."""
    if not eligible:
        return []

    # SQL has checked the full interval. Make a whole-shift alternative a special case
    # of the same hourly assignment model, then evaluate its exact marginal cost.
    ordered_by_id = sorted(eligible, key=lambda row: row["employee_id"])
    hours = eligible[0]["window_minutes"] // config.PLANNING_SLOT_MINUTES
    window = Interval(0, hours)
    whole_shift = tuple(
        LinearBound({"metric": "add", "terms": [
            {"metric": "assignment_sum", "employee_id": row["employee_id"]},
            _weighted_assignment(row["employee_id"], -hours),
        ]}, "==", 0)
        for row in ordered_by_id
    )
    request = SolveRequest(
        store_id=eligible[0]["store_id"],
        work_date=date.fromisoformat(eligible[0]["business_date"]),
        windows=(window,),
        employees=tuple(
            Employee(row["employee_id"], frozenset(), row["employment_type"] == "PART_TIME",
                     (window,), 0, 0, hours, hours, hours)
            for row in ordered_by_id
        ),
        original=(),
        constraints=whole_shift + (
            LinearBound({"metric": "assignment_sum"}, "==", hours, "one-whole-gap-replacement"),
        ),
        objectives=(
            ObjectiveSpec({"metric": "add", "terms": [
                _weighted_assignment(row["employee_id"], -round(row["total_score"] * 100))
                for row in ordered_by_id
            ]}, priority=1),
            ObjectiveSpec({"metric": "add", "terms": [
                _weighted_assignment(row["employee_id"], row["cost_estimate_cents"])
                for row in ordered_by_id
            ]}, priority=2),
            ObjectiveSpec({"metric": "add", "terms": [
                _weighted_assignment(row["employee_id"], index) for index, row in enumerate(ordered_by_id)
            ]}, priority=3),
        ),
        time_limit_seconds=3.0,
    )

    by_id = {row["employee_id"]: row for row in eligible}
    ranked = []
    try:
        solved = solve_alternatives(request, max_plans=len(eligible))
        for result in (solved.primary, *solved.alternatives):
            if result.status != "OPTIMAL" or result.plan is None:
                break
            [shift] = result.plan.shifts
            row = by_id.pop(shift.employee_id)
            row["score_detail"]["solver"] = {
                "method": "cp_sat",
                "status": result.status,
                "objective_values": [item.value for item in result.plan.objectives],
            }
            ranked.append(row)
    except (InvalidSolveRequest, SolverExecutionError):
        logger.exception("Unable to optimize whole-gap replacements")

    # The same three ordered keys yield the exact order for this single-employee model.
    for row in sorted(by_id.values(),
                      key=lambda item: (-item["total_score"], item["cost_estimate_cents"], item["employee_id"])):
        row["score_detail"]["solver"] = {"method": "rule_sort", "status": "FALLBACK"}
        ranked.append(row)
    return ranked
