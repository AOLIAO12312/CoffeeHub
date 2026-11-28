"""Hourly replacement planning for an entire single-person coverage gap."""
from __future__ import annotations

from datetime import date, timedelta
import logging
from typing import Any

from . import config, rules
from .solver import Employee, Interval, LinearBound, LockAssignment, MinimumCoverage, ObjectiveSpec
from .solver import SolveRequest, SolverExecutionError, solve_alternatives


logger = logging.getLogger(__name__)


def hourly_slots(start_at: str, end_at: str) -> tuple[tuple[str, str], ...]:
    start, end = rules.ts(start_at), rules.ts(end_at)
    duration = (end - start).total_seconds()
    slot_seconds = config.PLANNING_SLOT_MINUTES * 60
    if duration <= 0 or duration % slot_seconds:
        return ()
    edges = [(start + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
             for offset in range(0, int(duration) + 1, slot_seconds)]
    return tuple(zip(edges, edges[1:]))


def applicable(start_at: str, end_at: str) -> bool:
    return len(hourly_slots(start_at, end_at)) >= config.MIN_REPLACEMENT_HOURS


def _assignment(name: str, slot: int) -> dict:
    return {"metric": "assignment", "employee_id": name, "interval": [slot, slot + 1]}


def _add(*terms: dict) -> dict:
    return {"metric": "add", "terms": list(terms)}


def _scale(term: dict, factor: int) -> dict:
    return {"metric": "scale", "expression": term, "factor": factor}


def _constant(value: int) -> dict:
    return {"metric": "constant", "value": value}


def _positive(term: dict) -> dict:
    return {"metric": "positive_part", "expression": term}


def _cost_expression(row: dict, maximum: int, count: dict) -> dict:
    # Express the real minute-based step cost as a sum of changes in the hourly slope.
    costs = [rules.marginal_cost_cents(row, offset * config.PLANNING_SLOT_MINUTES)
             for offset in range(maximum + 1)]
    terms = [_scale(count, costs[1])]
    for offset in range(1, maximum):
        change = costs[offset + 1] - 2 * costs[offset] + costs[offset - 1]
        if change:
            terms.append(_scale(_positive(_add(count, _constant(-offset))), change))
    return _add(*terms)


def _remaining(row: dict, limit: int) -> int:
    left = min(row["weekly_cap_minutes"] - row["weekly_minutes"],
               row["daily_cap_minutes"] - row["daily_minutes"])
    return min(limit, left // config.PLANNING_SLOT_MINUTES)


def prepare(db, gap: dict, excluded: set[str], confirmed: list[dict]) -> dict:
    slots = hourly_slots(gap["window_start_at"], gap["window_end_at"])
    length = len(slots)
    result: dict[str, Any] = {"plans": [], "status": "INFEASIBLE", "uncovered": []}
    if length < config.MIN_REPLACEMENT_HOURS or length > 24:
        return {**result, "status": "UNSUPPORTED_WINDOW"}

    available: dict[str, list[int]] = {}
    roster: dict[str, dict] = {}
    for hour, (start, end) in enumerate(slots):
        candidates = [
            row for row in rules.candidate_rows(db, gap["gap_id"], start, end)
            if row["employee_id"] not in excluded and rules.judge_candidate(row)[0] == "ELIGIBLE"
        ]
        if not candidates:
            result["uncovered"].append([config.utc_to_local(start), config.utc_to_local(end)])
        for row in candidates:
            name = row["employee_id"]
            roster[name] = row
            available.setdefault(name, []).append(hour)
    if result["uncovered"]:
        return result

    window = Interval(0, length)
    employees = []
    constraints = [MinimumCoverage(window, 1), LinearBound({"metric": "assignment_sum"}, "==", length)]
    objectives = [ObjectiveSpec({"metric": "schedule_disruption"}, priority=1)]
    for name, row in sorted(roster.items()):
        maximum = _remaining(row, length)
        employees.append(Employee(name, frozenset(), row["employment_type"] == "PART_TIME",
                                  tuple(Interval(hour, hour + 1) for hour in available[name]),
                                  0, 0, maximum, maximum, maximum))
        count = {"metric": "assignment_sum", "employee_id": name}
        starts = _add(_assignment(name, 0), *(
            _positive(_add(_assignment(name, hour), _scale(_assignment(name, hour - 1), -1)))
            for hour in range(1, length)
        ))
        constraints.extend((
            LinearBound(starts, "<=", 1),
            LinearBound(_add(count, _scale(starts, -config.MIN_REPLACEMENT_HOURS)), ">=", 0),
        ))
        objectives.append(ObjectiveSpec(_cost_expression(row, maximum, count), priority=2))
    for option in confirmed:
        name = option["employee_id"]
        start = next((index for index, pair in enumerate(slots)
                      if pair[0] == option["coverage_start_at"]), None)
        end = next((index + 1 for index, pair in enumerate(slots)
                    if pair[1] == option["coverage_end_at"]), None)
        if name not in roster or start is None or end is None or start >= end:
            return result
        constraints.extend((LockAssignment(name, Interval(start, end)),
                            LinearBound({"metric": "assignment_sum", "employee_id": name}, "==", end - start)))

    first_row = next(iter(roster.values()))
    try:
        solved = solve_alternatives(SolveRequest(
            first_row["store_id"], date.fromisoformat(first_row["business_date"]), (window,),
            tuple(employees), (), tuple(constraints), tuple(objectives), time_limit_seconds=3.0,
        ), max_plans=3)
    except SolverExecutionError:
        logger.exception("Hourly relay solver failed for gap %s", gap["gap_id"])
        return {**result, "status": "SOLVER_ERROR"}
    result["status"] = solved.primary.status
    for item in (solved.primary, *solved.alternatives):
        if item.plan is None:
            continue
        segments = []
        for shift in sorted(item.plan.shifts, key=lambda entry: entry.interval.start):
            name = shift.employee_id
            start, end = slots[shift.interval.start][0], slots[shift.interval.end - 1][1]
            minutes = (shift.interval.end - shift.interval.start) * config.PLANNING_SLOT_MINUTES
            segments.append({
                "employee_id": name, "name": roster[name]["name"],
                "start_at": start, "end_at": end,
                "start_local": config.utc_to_local(start), "end_local": config.utc_to_local(end),
                "minutes": minutes, "cost_cents": rules.marginal_cost_cents(roster[name], minutes),
            })
        result["plans"].append({"status": item.status, "segments": segments,
                                "cost_cents": sum(item["cost_cents"] for item in segments)})
    return result


def member_failure(db, gap_id: int, option: dict) -> str | None:
    slots = hourly_slots(option["coverage_start_at"], option["coverage_end_at"])
    if len(slots) < config.MIN_REPLACEMENT_HOURS:
        return "连续补位未达到规定的最短工时"
    for start, end in slots:
        row = next((row for row in rules.candidate_rows(db, gap_id, start, end)
                    if row["employee_id"] == option["employee_id"]), None)
        if row is None:
            return "当前候补已不在可用员工名单中"
        eligibility, _, reason = rules.judge_candidate(row)
        if eligibility != "ELIGIBLE":
            return reason
        if _remaining(row, len(slots)) < len(slots):
            return "合计补位工时超过日或周工时上限"
    return None
