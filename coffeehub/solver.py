"""Single-store, single-day rescheduling on one-hour slots."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date
from math import isfinite
from time import monotonic
from typing import TYPE_CHECKING, Literal

from .solver_ir import (
    INTEGER_LIMIT,
    OPERATORS,
    IntExpression,
    InvalidSolveRequest,
    LinearBound,
    ObjectiveSpec,
    add_terms,
    compile_expression,
    penalty,
    require_array,
    require_code,
    require_integer,
    require_object,
    scale_term,
)

if TYPE_CHECKING:
    from ortools.sat.python import cp_model


Objective = Literal["schedule_disruption", "payroll_delta", "overtime_hours"]
Status = Literal["OPTIMAL", "FEASIBLE", "INFEASIBLE", "UNKNOWN"]
DistinctBy = Literal["added_employees", "assignments"]
PlanKey = str | tuple[str, int]
OBJECTIVES = ("schedule_disruption", "payroll_delta", "overtime_hours")


class SolverExecutionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Interval:
    """Half-open, store-local hours. End may be 24."""

    start: int
    end: int

    def hours(self, field: str) -> range:
        if (type(self.start) is not int or type(self.end) is not int
                or not 0 <= self.start < self.end <= 24):
            raise InvalidSolveRequest(field, "expected whole hours with 0 <= start < end <= 24")
        return range(self.start, self.end)


@dataclass(frozen=True)
class Employee:
    employee_id: str
    skills: frozenset[str]
    part_time: bool
    available: tuple[Interval, ...]
    normal_rate_cents: int
    overtime_rate_cents: int
    normal_week_hours: int
    max_week_hours: int
    max_day_hours: int
    # Completed hours plus scheduled hours outside this request's windows.
    fixed_week_hours: int = 0
    fixed_day_hours: int = 0

    def weekly_pay(self, hours: int) -> int:
        overtime = max(0, hours - self.normal_week_hours)
        return (hours - overtime) * self.normal_rate_cents + overtime * self.overtime_rate_cents


@dataclass(frozen=True)
class Shift:
    employee_id: str
    interval: Interval


@dataclass(frozen=True)
class MinimumCoverage:
    interval: Interval
    minimum: int
    skill: str | None = None
    part_time: bool | None = None
    rule_id: str | None = None


@dataclass(frozen=True)
class Unavailable:
    employee_id: str
    interval: Interval
    rule_id: str | None = None


@dataclass(frozen=True)
class LockAssignment:
    employee_id: str
    interval: Interval
    working: bool = True
    rule_id: str | None = None


@dataclass(frozen=True)
class CoverageGroup:
    skill: str | None = None
    part_time: bool | None = None


@dataclass(frozen=True)
class StorePolicy:
    """The store's trusted business hours and mandatory coverage."""

    store_id: str
    business_windows: tuple[Interval, ...]
    coverage: tuple[MinimumCoverage, ...]
    exclusive_roles: tuple[CoverageGroup, ...] = ()


Constraint = MinimumCoverage | Unavailable | LockAssignment | LinearBound


@dataclass(frozen=True)
class SolveRequest:
    store_id: str
    work_date: date
    windows: tuple[Interval, ...]
    employees: tuple[Employee, ...]
    # Assignments within the requested windows. Other hours belong in fixed hours.
    original: tuple[Shift, ...]
    # Rules apply to their intersection with the requested windows.
    constraints: tuple[Constraint, ...]
    objectives: tuple[Objective | ObjectiveSpec, ...] = ("schedule_disruption", "payroll_delta")
    time_limit_seconds: float = 5.0
    policy: StorePolicy | None = None


@dataclass(frozen=True)
class ShiftChange:
    shift: Shift
    kind: Literal["added", "removed", "unavailable"]


@dataclass(frozen=True)
class ObjectiveValue:
    name: str
    value: int
    proven_optimal: bool
    priority: int | None = None


@dataclass(frozen=True)
class PreferenceValue:
    objective_id: str
    description: str | None
    priority: int
    weight: int
    actual_value: int
    operator: str | None
    target: int | None
    violation: int | None
    weighted_penalty: int | None


@dataclass(frozen=True)
class EmployeeHours:
    employee_id: str
    day_before: int
    day_after: int
    week_before: int
    week_after: int


@dataclass(frozen=True)
class SchedulePlan:
    shifts: tuple[Shift, ...]
    changes: tuple[ShiftChange, ...]
    hours: tuple[EmployeeHours, ...]
    objectives: tuple[ObjectiveValue, ...]
    affected_employees: int
    changed_slots: int
    wages_before_cents: int
    wages_after_cents: int
    preferences: tuple[PreferenceValue, ...] = ()

    @property
    def wage_delta_cents(self) -> int:
        return self.wages_after_cents - self.wages_before_cents


@dataclass(frozen=True)
class CoverageShortage:
    rule_index: int
    interval: Interval
    skill: str | None
    part_time: bool | None
    required: int
    max_eligible: int
    field: str | None = None
    rule_id: str | None = None


@dataclass(frozen=True)
class ConflictRule:
    field: str
    kind: Literal["coverage", "availability", "unavailable", "lock", "daily_limit", "weekly_limit",
                  "linear_bound", "exclusive_roles"]
    employee_id: str | None = None
    interval: Interval | None = None
    rule_id: str | None = None


@dataclass(frozen=True)
class Infeasibility:
    shortages: tuple[CoverageShortage, ...] = ()
    conflicting_rules: tuple[ConflictRule, ...] = ()


@dataclass(frozen=True)
class SolveResult:
    status: Status
    plan: SchedulePlan | None = None
    infeasibility: Infeasibility | None = None


@dataclass(frozen=True)
class RankedPlans:
    primary: SolveResult
    alternatives: tuple[SolveResult, ...]
    stop_reason: Literal["LIMIT", "EXHAUSTED", "TIME_LIMIT", "INFEASIBLE"]


def _interval_hours(interval: Interval, field: str) -> range:
    if not isinstance(interval, Interval):
        raise InvalidSolveRequest(field, "expected an Interval")
    return interval.hours(field)


def _window_slots(windows: tuple[Interval, ...], field: str) -> set[int]:
    slots = [hour for index, window in enumerate(require_array(windows, field))
             for hour in _interval_hours(window, f"{field}[{index}]")]
    if not slots or len(set(slots)) != len(slots):
        raise InvalidSolveRequest(field, "expected one or more nonoverlapping windows")
    return set(slots)


def _check_coverage_filter(skill: str | None, part_time: bool | None, field: str) -> None:
    if skill is not None:
        require_code(skill, f"{field}.skill")
    if part_time is not None and type(part_time) is not bool:
        raise InvalidSolveRequest(f"{field}.part_time", "expected a boolean or None")


def _check_policy(policy: StorePolicy, store_id: str, slots: set[int]) -> None:
    if not isinstance(policy, StorePolicy):
        raise InvalidSolveRequest("policy", "expected a trusted StorePolicy")
    if policy.store_id != store_id:
        raise InvalidSolveRequest("policy.store_id", "policy is for a different store")
    business_hours = _window_slots(policy.business_windows, "policy.business_windows")
    if not slots <= business_hours:
        raise InvalidSolveRequest("windows", "optimization window extends outside business hours")

    coverage: dict[CoverageGroup, set[int]] = {}
    for index, rule in enumerate(require_array(policy.coverage, "policy.coverage")):
        field = f"policy.coverage[{index}]"
        if not isinstance(rule, MinimumCoverage):
            raise InvalidSolveRequest(field, "expected mandatory MinimumCoverage")
        _check_coverage_filter(rule.skill, rule.part_time, field)
        covered = _interval_hours(rule.interval, f"{field}.interval")
        coverage.setdefault(CoverageGroup(rule.skill, rule.part_time), set()).update(covered)
    if not coverage:
        raise InvalidSolveRequest("policy.coverage", "expected mandatory business coverage")
    for group, covered in coverage.items():
        missing = sorted(business_hours - covered)
        if missing:
            hours = ", ".join(f"{hour:02d}:00" for hour in missing)
            raise InvalidSolveRequest("policy.coverage", f"{group} is missing business hours: {hours}")

    declared_roles = set()
    for index, group in enumerate(require_array(policy.exclusive_roles, "policy.exclusive_roles")):
        field = f"policy.exclusive_roles[{index}]"
        if not isinstance(group, CoverageGroup):
            raise InvalidSolveRequest(field, "expected a CoverageGroup")
        _check_coverage_filter(group.skill, group.part_time, field)
        if group == CoverageGroup() or group not in coverage or group in declared_roles:
            raise InvalidSolveRequest(field, "expected a unique, specific group in mandatory coverage")
        declared_roles.add(group)


def _rules(request: SolveRequest) -> Iterator[tuple[int, str, Constraint]]:
    if request.policy is not None:
        for index, rule in enumerate(request.policy.coverage):
            yield index, f"policy.coverage[{index}]", rule
    for index, rule in enumerate(request.constraints):
        yield index, f"constraints[{index}]", rule


def _validate_objectives(objectives: tuple[Objective | ObjectiveSpec, ...]) -> None:
    modes = require_array(objectives, "objectives")
    if not modes:
        raise InvalidSolveRequest("objectives", "expected at least one objective")
    if all(isinstance(item, str) for item in modes):
        if any(name not in OBJECTIVES for name in modes) or len(set(modes)) != len(modes):
            raise InvalidSolveRequest("objectives", "expected supported, unique objective names")
        return
    if not all(isinstance(item, ObjectiveSpec) for item in modes):
        raise InvalidSolveRequest("objectives", "use either objective names or ObjectiveSpec entries")
    ids = set()
    for index, spec in enumerate(modes):
        field = f"objectives[{index}]"
        require_integer(spec.priority, f"{field}.priority", minimum=1)
        require_integer(spec.weight, f"{field}.weight", minimum=0)
        objective_id = require_code(spec.objective_id if spec.objective_id is not None else field,
                                    f"{field}.objective_id")
        if objective_id in ids:
            raise InvalidSolveRequest(f"{field}.objective_id", "duplicate objective ID")
        ids.add(objective_id)
        if spec.description is not None:
            require_code(spec.description, f"{field}.description")
        if spec.operator is not None:
            if spec.operator not in OPERATORS:
                raise InvalidSolveRequest(f"{field}.operator", "expected <=, >= or ==")
            require_integer(spec.target, f"{field}.target")
        elif spec.target is not None:
            raise InvalidSolveRequest(f"{field}.operator", "a target requires a comparison operator")


def _validate(request: SolveRequest) -> tuple[list[int], set[tuple[str, int]]]:
    if not isinstance(request, SolveRequest):
        raise InvalidSolveRequest("request", "expected a SolveRequest")
    require_code(request.store_id, "store_id")
    if type(request.work_date) is not date:
        raise InvalidSolveRequest("work_date", "expected a local date")
    if (type(request.time_limit_seconds) not in (float, int)
            or not 0 < request.time_limit_seconds <= INTEGER_LIMIT
            or not isfinite(request.time_limit_seconds)):
        raise InvalidSolveRequest("time_limit_seconds", "expected a finite positive limit")
    _validate_objectives(request.objectives)
    window_slots = _window_slots(request.windows, "windows")
    if request.policy is not None:
        _check_policy(request.policy, request.store_id, window_slots)

    employee_ids: set[str] = set()
    for index, employee in enumerate(require_array(request.employees, "employees")):
        field = f"employees[{index}]"
        if not isinstance(employee, Employee):
            raise InvalidSolveRequest(field, "expected an Employee")
        employee_id = require_code(employee.employee_id, f"{field}.employee_id")
        if employee_id in employee_ids:
            raise InvalidSolveRequest(f"{field}.employee_id", "duplicate employee ID")
        employee_ids.add(employee_id)
        if not isinstance(employee.skills, (set, frozenset)):
            raise InvalidSolveRequest(f"{field}.skills", "expected a set of skill codes")
        for skill in employee.skills:
            require_code(skill, f"{field}.skills")
        if type(employee.part_time) is not bool:
            raise InvalidSolveRequest(f"{field}.part_time", "expected a boolean")
        for name in ("normal_rate_cents", "overtime_rate_cents", "normal_week_hours",
                     "max_week_hours", "max_day_hours", "fixed_week_hours", "fixed_day_hours"):
            require_integer(getattr(employee, name), f"{field}.{name}", minimum=0)
        if employee.normal_week_hours > employee.max_week_hours:
            raise InvalidSolveRequest(f"{field}.normal_week_hours", "exceeds the weekly maximum")
        if employee.fixed_day_hours > employee.fixed_week_hours:
            raise InvalidSolveRequest(f"{field}.fixed_day_hours", "exceeds the fixed weekly hours")
        for number, interval in enumerate(require_array(employee.available, f"{field}.available")):
            _interval_hours(interval, f"{field}.available[{number}]")

    original: set[tuple[str, int]] = set()
    for index, shift in enumerate(require_array(request.original, "original")):
        field = f"original[{index}]"
        if not isinstance(shift, Shift):
            raise InvalidSolveRequest(field, "expected a Shift")
        if require_code(shift.employee_id, f"{field}.employee_id") not in employee_ids:
            raise InvalidSolveRequest(f"{field}.employee_id", "unknown employee")
        for hour in _interval_hours(shift.interval, f"{field}.interval"):
            key = (shift.employee_id, hour)
            if hour not in window_slots or key in original:
                raise InvalidSolveRequest(field, "assignment outside the window or repeated")
            original.add(key)

    require_array(request.constraints, "constraints")
    rule_ids = set()
    for _, field, rule in _rules(request):
        if isinstance(rule, MinimumCoverage):
            require_integer(rule.minimum, f"{field}.minimum", minimum=0)
            _check_coverage_filter(rule.skill, rule.part_time, field)
        elif isinstance(rule, (Unavailable, LockAssignment)):
            if require_code(rule.employee_id, f"{field}.employee_id") not in employee_ids:
                raise InvalidSolveRequest(f"{field}.employee_id", "unknown employee")
            if isinstance(rule, LockAssignment) and type(rule.working) is not bool:
                raise InvalidSolveRequest(f"{field}.working", "expected a boolean")
        elif isinstance(rule, LinearBound):
            if rule.operator not in OPERATORS:
                raise InvalidSolveRequest(f"{field}.operator", "expected <=, >= or ==")
            require_integer(rule.value, f"{field}.value")
        else:
            raise InvalidSolveRequest(field, "unsupported constraint type")
        if not isinstance(rule, LinearBound):
            _interval_hours(rule.interval, f"{field}.interval")
        rule_id = require_code(rule.rule_id if rule.rule_id is not None else field, f"{field}.rule_id")
        if rule_id in rule_ids:
            raise InvalidSolveRequest(f"{field}.rule_id", "duplicate rule ID")
        rule_ids.add(rule_id)
    return sorted(window_slots), original


def _shifts(cells: set[tuple[str, int]]) -> tuple[Shift, ...]:
    shifts: list[Shift] = []
    for employee_id, hour in sorted(cells):
        if shifts and shifts[-1].employee_id == employee_id and shifts[-1].interval.end == hour:
            shifts[-1] = Shift(employee_id, Interval(shifts[-1].interval.start, hour + 1))
        else:
            shifts.append(Shift(employee_id, Interval(hour, hour + 1)))
    return tuple(shifts)


def solve(request: SolveRequest) -> SolveResult:
    slots, original = _validate(request)
    return _run_solver(request, slots, original)


def _load_cp_sat():
    try:
        from ortools.sat.python import cp_model
    except (ImportError, OSError) as error:
        raise SolverExecutionError("could not load the scheduling backend") from error
    return cp_model


def _run_solver(request: SolveRequest, slots: list[int], original: set[tuple[str, int]], *,
                excluded: tuple[frozenset[PlanKey], ...] = (),
                distinct_by: DistinctBy = "added_employees", deadline: float | None = None) -> SolveResult:
    try:
        return _solve(request, slots, original, excluded=excluded, distinct_by=distinct_by, deadline=deadline)
    except (InvalidSolveRequest, SolverExecutionError):
        raise
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, OverflowError) as error:
        raise SolverExecutionError("could not build or run the scheduling model") from error


def solve_alternatives(request: SolveRequest, *, max_plans: int = 3,
                       distinct_by: DistinctBy = "added_employees") -> RankedPlans:
    """Rank distinct feasible plans under one shared deadline."""
    require_integer(max_plans, "max_plans", minimum=1)
    if distinct_by not in ("added_employees", "assignments"):
        raise InvalidSolveRequest("distinct_by", "expected added_employees or assignments")
    slots, original = _validate(request)
    _load_cp_sat()
    deadline = monotonic() + request.time_limit_seconds
    results: list[SolveResult] = []
    excluded: list[frozenset[PlanKey]] = []
    for _ in range(max_plans):
        result = _run_solver(request, slots, original, excluded=tuple(excluded),
                             distinct_by=distinct_by, deadline=deadline)
        if not results:
            results.append(result)
            if result.status == "INFEASIBLE":
                return RankedPlans(result, (), "INFEASIBLE")
        elif result.status == "INFEASIBLE":
            return RankedPlans(results[0], tuple(results[1:]), "EXHAUSTED")
        elif result.plan is not None:
            results.append(result)
        if result.status in ("UNKNOWN", "FEASIBLE"):
            return RankedPlans(results[0], tuple(results[1:]), "TIME_LIMIT")

        cells = {(shift.employee_id, hour) for shift in result.plan.shifts
                 for hour in range(shift.interval.start, shift.interval.end)}
        signature = ({employee_id for employee_id, _ in cells - original}
                     if distinct_by == "added_employees" else cells)
        excluded.append(frozenset(signature))
        if len(results) < max_plans and monotonic() >= deadline:
            return RankedPlans(results[0], tuple(results[1:]), "TIME_LIMIT")
    return RankedPlans(results[0], tuple(results[1:]), "LIMIT")


def _payload_interval(raw: object, field: str) -> Interval:
    endpoints = require_array(raw, field)
    if len(endpoints) != 2:
        raise InvalidSolveRequest(field, "expected [start, end]")
    interval = Interval(*endpoints)
    _interval_hours(interval, field)
    return interval


def _agent_rule(raw: object, field: str) -> Constraint:
    body = require_object(raw, field)
    kind = body.get("type")
    rule_id = require_code(body.get("id", field), f"{field}.id")
    common = {"type", "id"}
    if kind == "linear_bound":
        require_object(body, field, common | {"expression", "operator", "value"})
        return LinearBound(body.get("expression"), body.get("operator"), body.get("value"), rule_id)
    if kind == "minimum_coverage":
        require_object(body, field, common | {"interval", "minimum", "skill", "part_time"})
    elif kind == "unavailable":
        require_object(body, field, common | {"interval", "employee_id"})
    elif kind == "lock_assignment":
        require_object(body, field, common | {"interval", "employee_id", "working"})
    else:
        raise InvalidSolveRequest(f"{field}.type", "unsupported rule type")
    interval = _payload_interval(body.get("interval"), f"{field}.interval")
    if kind == "minimum_coverage":
        return MinimumCoverage(interval, body.get("minimum"), body.get("skill"), body.get("part_time"), rule_id)
    if kind == "unavailable":
        return Unavailable(body.get("employee_id"), interval, rule_id)
    return LockAssignment(body.get("employee_id"), interval, body.get("working", True), rule_id)


def _agent_objective(raw: object, index: int) -> ObjectiveSpec:
    field = f"agent.objectives[{index}]"
    body = require_object(raw, field)
    metadata = {"priority", "weight", "id", "description", "operator", "target"}
    if "metric" in body:
        expression = {key: value for key, value in body.items() if key not in metadata}
    else:
        require_object(body, field, metadata | {"expression"})
        expression = body.get("expression")
    objective_id = require_code(body.get("id", field), f"{field}.id")
    return ObjectiveSpec(expression, body.get("priority", index + 1), body.get("weight", 1),
                         objective_id, body.get("description"), body.get("operator"), body.get("target"))


def _agent_request(request: SolveRequest, payload: dict) -> SolveRequest:
    if not isinstance(request, SolveRequest) or not isinstance(request.policy, StorePolicy):
        raise InvalidSolveRequest("policy", "Agent calls require a trusted StorePolicy")
    body = require_object(payload, "agent", {"hard_constraints", "objectives"})
    added = tuple(_agent_rule(rule, f"agent.hard_constraints[{index}]")
                  for index, rule in enumerate(require_array(body.get("hard_constraints", ()),
                                                              "agent.hard_constraints")))
    objectives = request.objectives
    if "objectives" in body:
        objectives = tuple(_agent_objective(spec, index) for index, spec in enumerate(
            require_array(body["objectives"], "agent.objectives")))
    existing = require_array(request.constraints, "constraints")
    return replace(request, constraints=existing + added, objectives=objectives)


def solve_agent(request: SolveRequest, payload: dict) -> SolveResult:
    """Layer a JSON-shaped proposal on a trusted request and its store policy."""
    return solve(_agent_request(request, payload))


def solve_agent_alternatives(request: SolveRequest, payload: dict, *, max_plans: int = 3,
                             distinct_by: DistinctBy = "added_employees") -> RankedPlans:
    return solve_alternatives(_agent_request(request, payload), max_plans=max_plans, distinct_by=distinct_by)


def _matches_coverage(employee: Employee, rule: MinimumCoverage | CoverageGroup) -> bool:
    return ((rule.skill is None or rule.skill in employee.skills)
            and (rule.part_time is None or employee.part_time == rule.part_time))


def _add_group(model: cp_model.CpModel, assumptions: dict[int, ConflictRule] | None, rule: ConflictRule,
               expressions: list[cp_model.BoundedLinearExpression | bool]) -> None:
    if not expressions:
        return
    if assumptions is None:
        for expression in expressions:
            model.add(expression)
        return
    indicator = model.new_bool_var(f"rule_{len(assumptions)}")
    model.add_assumption(indicator)
    assumptions[indicator.index] = rule
    for expression in expressions:
        model.add(expression).only_enforce_if(indicator)


def _model_assignments(model: cp_model.CpModel, request: SolveRequest, slots: list[int],
                       assumptions: dict[int, ConflictRule] | None
                       ) -> tuple[dict[tuple[str, int], cp_model.IntVar], set[tuple[str, int]]]:
    assignments = {
        (employee.employee_id, hour): model.new_bool_var(f"work_{employee.employee_id}_{hour}")
        for employee in request.employees for hour in slots
    }
    available: set[tuple[str, int]] = set()
    roles = request.policy.exclusive_roles if request.policy else ()
    role_vars: dict[tuple[CoverageGroup, str, int], cp_model.IntVar] = {}
    exclusive_constraints = []
    for employee in request.employees:
        eligible_roles = [(index, role) for index, role in enumerate(roles) if _matches_coverage(employee, role)]
        if not eligible_roles:
            continue
        for hour in slots:
            employee_roles = []
            for index, role in eligible_roles:
                variable = model.new_bool_var(f"role_{index}_{employee.employee_id}_{hour}")
                role_vars[role, employee.employee_id, hour] = variable
                model.add(variable <= assignments[employee.employee_id, hour])
                employee_roles.append(variable)
            if len(employee_roles) > 1:
                exclusive_constraints.append(sum(employee_roles) <= 1)
    _add_group(model, assumptions, ConflictRule("policy.exclusive_roles", "exclusive_roles"), exclusive_constraints)

    for index, employee in enumerate(request.employees):
        employee_id = employee.employee_id
        field = f"employees[{index}]"
        available_hours = {hour for interval in employee.available
                           for hour in range(interval.start, interval.end)}
        available.update((employee_id, hour) for hour in slots if hour in available_hours)
        _add_group(model, assumptions, ConflictRule(f"{field}.available", "availability", employee_id), [
            assignments[employee_id, hour] == 0 for hour in slots if hour not in available_hours
        ])
        window_hours = sum(assignments[employee_id, hour] for hour in slots)
        _add_group(model, assumptions, ConflictRule(f"{field}.max_day_hours", "daily_limit", employee_id), [
            employee.fixed_day_hours + window_hours <= employee.max_day_hours,
        ])
        _add_group(model, assumptions, ConflictRule(f"{field}.max_week_hours", "weekly_limit", employee_id), [
            employee.fixed_week_hours + window_hours <= employee.max_week_hours,
        ])

    for _, field, rule in _rules(request):
        if isinstance(rule, LinearBound):
            continue
        active_hours = [hour for hour in slots if rule.interval.start <= hour < rule.interval.end]
        if isinstance(rule, Unavailable):
            available.difference_update((rule.employee_id, hour) for hour in active_hours)
            _add_group(model, assumptions, ConflictRule(field, "unavailable", rule.employee_id,
                                                       rule.interval, rule.rule_id), [
                assignments[rule.employee_id, hour] == 0 for hour in active_hours
            ])
        elif isinstance(rule, MinimumCoverage):
            eligible = [employee.employee_id for employee in request.employees
                        if _matches_coverage(employee, rule)]
            coverage_group = CoverageGroup(rule.skill, rule.part_time)
            totals = [
                sum(role_vars[coverage_group, employee_id, hour] for employee_id in eligible)
                if coverage_group in roles else sum(assignments[employee_id, hour] for employee_id in eligible)
                for hour in active_hours
            ]
            _add_group(model, assumptions, ConflictRule(field, "coverage", interval=rule.interval,
                                                       rule_id=rule.rule_id),
                       [total >= rule.minimum for total in totals])
        elif isinstance(rule, LockAssignment):
            _add_group(model, assumptions, ConflictRule(field, "lock", rule.employee_id,
                                                       rule.interval, rule.rule_id), [
                assignments[rule.employee_id, hour] == int(rule.working) for hour in active_hours
            ])
    return assignments, available


def _coverage_shortages(request: SolveRequest, slots: list[int],
                        available: set[tuple[str, int]]) -> tuple[CoverageShortage, ...]:
    locked_off = {(rule.employee_id, hour) for _, _, rule in _rules(request)
                  if isinstance(rule, LockAssignment) and not rule.working
                  for hour in range(rule.interval.start, rule.interval.end)}
    shortages: list[CoverageShortage] = []
    for index, field, rule in _rules(request):
        if not isinstance(rule, MinimumCoverage):
            continue
        eligible = [employee.employee_id for employee in request.employees
                    if _matches_coverage(employee, rule)
                    and employee.fixed_day_hours < employee.max_day_hours
                    and employee.fixed_week_hours < employee.max_week_hours]
        for hour in slots:
            if not rule.interval.start <= hour < rule.interval.end:
                continue
            count = sum((employee_id, hour) in available and (employee_id, hour) not in locked_off
                        for employee_id in eligible)
            if count >= rule.minimum:
                continue
            if (shortages and shortages[-1].field == field
                    and shortages[-1].max_eligible == count and shortages[-1].interval.end == hour):
                previous = shortages[-1]
                shortages[-1] = replace(previous, interval=Interval(previous.interval.start, hour + 1))
            else:
                shortages.append(CoverageShortage(
                    index, Interval(hour, hour + 1), rule.skill, rule.part_time, rule.minimum, count,
                    field, rule.rule_id,
                ))
    return tuple(shortages)


@dataclass(frozen=True)
class _ScheduleExpressions:
    model: cp_model.CpModel
    slots: list[int]
    original: set[tuple[str, int]]
    employees: dict[str, Employee]
    assignments: dict[tuple[str, int], cp_model.IntVar]
    available: set[tuple[str, int]]
    day_hours: dict[str, IntExpression]
    week_hours: dict[str, IntExpression]
    overtime: dict[str, IntExpression]
    metrics: dict[str, IntExpression]
    affected_count: cp_model.LinearExpr | int
    changed_count: cp_model.LinearExpr | int
    wages_before: int
    wages_after: cp_model.LinearExpr | int

    def _employee_id(self, value: object, field: str) -> str:
        employee_id = require_code(value, field)
        if employee_id not in self.employees:
            raise InvalidSolveRequest(field, "unknown employee")
        return employee_id

    def _employee_ids(self, args: dict, field: str) -> tuple[str, ...]:
        if "employee_ids" in args:
            if "employee_id" in args:
                raise InvalidSolveRequest(field, "choose employee_id or employee_ids")
            ids = tuple(self._employee_id(value, f"{field}.employee_ids[{index}]")
                        for index, value in enumerate(require_array(args["employee_ids"],
                                                                    f"{field}.employee_ids")))
            if not ids or len(set(ids)) != len(ids):
                raise InvalidSolveRequest(f"{field}.employee_ids", "expected nonempty, unique employee IDs")
            return ids
        if "employee_id" in args:
            return (self._employee_id(args["employee_id"], f"{field}.employee_id"),)
        return tuple(self.employees)

    def _expression_hours(self, args: dict, field: str) -> list[int]:
        if "interval" not in args:
            return self.slots
        interval = _payload_interval(args["interval"], f"{field}.interval")
        return [hour for hour in self.slots if interval.start <= hour < interval.end]

    def _resolve(self, metric: str, args: dict, field: str) -> IntExpression:
        if metric in ("payroll_delta", "schedule_disruption"):
            require_object(args, field, {"metric"})
            return self.metrics[metric]
        if metric == "employee_hours":
            require_object(args, field, {"metric", "employee_id", "period"})
            employee_id = self._employee_id(args.get("employee_id"), f"{field}.employee_id")
            period = args.get("period")
            if period not in ("day", "week"):
                raise InvalidSolveRequest(f"{field}.period", "expected day or week")
            return (self.day_hours if period == "day" else self.week_hours)[employee_id]
        if metric == "overtime_hours":
            require_object(args, field, {"metric", "employee_id", "employee_ids"})
            return add_terms([self.overtime[employee_id] for employee_id in self._employee_ids(args, field)], field)
        if metric == "assignment":
            require_object(args, field, {"metric", "employee_id", "interval"})
            employee_id = self._employee_id(args.get("employee_id"), f"{field}.employee_id")
            interval = _payload_interval(args.get("interval"), f"{field}.interval")
            if interval.end - interval.start != 1 or interval.start not in self.slots:
                raise InvalidSolveRequest(f"{field}.interval", "expected one hour inside the optimization window")
            return IntExpression(self.assignments[employee_id, interval.start], 0, 1)
        if metric in ("assignment_sum", "added_assignment_sum"):
            require_object(args, field, {"metric", "employee_id", "employee_ids", "interval", "skill", "part_time"})
            group = CoverageGroup(args.get("skill"), args.get("part_time"))
            _check_coverage_filter(group.skill, group.part_time, field)
            hours = self._expression_hours(args, field)
            keys = [(employee_id, hour) for employee_id in self._employee_ids(args, field)
                    if _matches_coverage(self.employees[employee_id], group)
                    for hour in hours
                    if metric == "assignment_sum" or (employee_id, hour) not in self.original]
            return IntExpression(sum(self.assignments[key] for key in keys), 0, len(keys))
        raise InvalidSolveRequest(f"{field}.metric", "unsupported expression metric")

    def compile(self, raw: dict, field: str) -> IntExpression:
        return compile_expression(self.model, raw, field, self._resolve)


def _model_schedule(model: cp_model.CpModel, request: SolveRequest, slots: list[int],
                    original: set[tuple[str, int]], assumptions: dict[int, ConflictRule] | None = None
                    ) -> _ScheduleExpressions:
    assignments, available = _model_assignments(model, request, slots, assumptions)
    reference = original & available

    affected_flags = []
    changes = []
    day_hours = {}
    week_hours = {}
    overtimes = {}
    wage_terms = []
    wages_before = 0
    max_wages = 0
    for employee in request.employees:
        employee_id = employee.employee_id
        employee_keys = [(employee_id, hour) for hour in slots]
        window_hours = sum(assignments[key] for key in employee_keys)
        weekly_hours = employee.fixed_week_hours + window_hours
        day_hours[employee_id] = IntExpression(employee.fixed_day_hours + window_hours,
                                              employee.fixed_day_hours, employee.fixed_day_hours + len(slots))
        week_hours[employee_id] = IntExpression(weekly_hours, employee.fixed_week_hours,
                                               employee.fixed_week_hours + len(slots))
        base_overtime = max(0, employee.fixed_week_hours - employee.normal_week_hours)
        max_overtime = max(0, week_hours[employee_id].high - employee.normal_week_hours)
        # Bounds come from all possible assignments, so they also hold when diagnosing a work limit.
        overtime = model.new_int_var(base_overtime, max_overtime, f"overtime_{employee_id}")
        model.add_max_equality(overtime, [0, weekly_hours - employee.normal_week_hours])
        overtimes[employee_id] = IntExpression(overtime, base_overtime, max_overtime)
        wage_terms.append(employee.normal_rate_cents * window_hours
                          + (employee.overtime_rate_cents - employee.normal_rate_cents)
                          * (overtime - base_overtime))
        max_wages += len(slots) * max(employee.normal_rate_cents, employee.overtime_rate_cents)
        fixed_pay = employee.weekly_pay(employee.fixed_week_hours)
        wages_before += employee.weekly_pay(
            employee.fixed_week_hours + sum(key in original for key in employee_keys)
        ) - fixed_pay

        employee_changes = [1 - assignments[key] if key in reference else assignments[key]
                            for key in employee_keys]
        affected = model.new_bool_var(f"affected_{employee_id}")
        model.add_max_equality(affected, employee_changes)
        affected_flags.append(affected)
        changes.extend(employee_changes)

    affected_count = sum(affected_flags)
    changed_count = sum(changes)
    wages_after = sum(wage_terms)
    require_integer(max_wages, "employees", minimum=0)
    maximum_changes = len(assignments)
    disruption = (maximum_changes + 1) * affected_count + changed_count
    metrics = {
        "schedule_disruption": IntExpression(disruption, 0,
                                             (maximum_changes + 1) * len(request.employees) + maximum_changes),
        "payroll_delta": IntExpression(wages_after - wages_before, -wages_before, max_wages - wages_before),
        "overtime_hours": add_terms(list(overtimes.values()), "employees"),
    }
    context = _ScheduleExpressions(
        model, slots, original, {employee.employee_id: employee for employee in request.employees},
        assignments, available, day_hours, week_hours, overtimes, metrics,
        affected_count, changed_count, wages_before, wages_after,
    )
    for _, field, rule in _rules(request):
        if not isinstance(rule, LinearBound):
            continue
        term = context.compile(rule.expression, f"{field}.expression").term
        if rule.operator == "<=":
            bound = term <= rule.value
        elif rule.operator == ">=":
            bound = term >= rule.value
        else:
            bound = term == rule.value
        rule_id = rule.rule_id if rule.rule_id is not None else field
        _add_group(model, assumptions, ConflictRule(field, "linear_bound", rule_id=rule_id), [bound])
    return context


@dataclass(frozen=True)
class _ObjectiveStage:
    name: str
    expression: IntExpression
    priority: int | None = None


@dataclass(frozen=True)
class _PreferenceMetric:
    spec: ObjectiveSpec
    objective_id: str
    actual: IntExpression
    violation: IntExpression | None
    weighted: IntExpression

    def read(self, solver: cp_model.CpSolver) -> PreferenceValue:
        return PreferenceValue(
            self.objective_id, self.spec.description, self.spec.priority, self.spec.weight,
            solver.value(self.actual.term), self.spec.operator, self.spec.target,
            solver.value(self.violation.term) if self.violation is not None else None,
            solver.value(self.weighted.term) if self.violation is not None else None,
        )


def _objective_stages(context: _ScheduleExpressions, objectives: tuple[Objective | ObjectiveSpec, ...]
                      ) -> tuple[tuple[_ObjectiveStage, ...], tuple[_PreferenceMetric, ...]]:
    if isinstance(objectives[0], str):
        return tuple(_ObjectiveStage(name, context.metrics[name]) for name in objectives), ()
    levels: dict[int, list[IntExpression]] = {}
    preferences = []
    for index, spec in enumerate(objectives):
        field = f"objectives[{index}]"
        actual = context.compile(spec.expression, f"{field}.expression")
        violation = (penalty(context.model, actual, spec.operator, spec.target, field)
                     if spec.operator is not None else None)
        weighted = scale_term(actual if violation is None else violation, spec.weight, f"{field}.weight")
        preferences.append(_PreferenceMetric(spec, spec.objective_id or field, actual, violation, weighted))
        levels.setdefault(spec.priority, []).append(weighted)
    stages = tuple(_ObjectiveStage(f"priority_{priority}", add_terms(levels[priority], f"priority_{priority}"),
                                   priority) for priority in sorted(levels))
    return stages, tuple(preferences)


def _diagnose(request: SolveRequest, context: _ScheduleExpressions, deadline: float) -> Infeasibility:
    from ortools.sat.python import cp_model

    shortages = _coverage_shortages(request, context.slots, context.available)
    if shortages or monotonic() >= deadline:
        return Infeasibility(shortages=shortages)

    model = cp_model.CpModel()
    assumptions: dict[int, ConflictRule] = {}
    _model_schedule(model, request, context.slots, context.original, assumptions)
    time_left = deadline - monotonic()
    if time_left <= 0:
        return Infeasibility()
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.max_time_in_seconds = time_left
    status = solver.solve(model)
    if status == cp_model.UNKNOWN:
        return Infeasibility()
    if status != cp_model.INFEASIBLE:
        raise SolverExecutionError(f"unexpected status during conflict diagnosis: {solver.status_name(status)}")
    core = solver.sufficient_assumptions_for_infeasibility()
    return Infeasibility(conflicting_rules=tuple(assumptions[index] for index in core))


def _exclude_plans(context: _ScheduleExpressions, excluded: tuple[frozenset[PlanKey], ...],
                   distinct_by: DistinctBy) -> None:
    if not excluded:
        return
    flags: dict[PlanKey, cp_model.IntVar] = {}
    if distinct_by == "assignments":
        flags.update(context.assignments)
    else:
        for employee_id in context.employees:
            additions = [context.assignments[employee_id, hour] for hour in context.slots
                         if (employee_id, hour) not in context.original]
            if len(additions) == 1:
                flags[employee_id] = additions[0]
            elif additions:
                flag = context.model.new_bool_var(f"added_employee_{employee_id}")
                context.model.add_max_equality(flag, additions)
                flags[employee_id] = flag
    for signature in excluded:
        context.model.add_bool_or(~flag if key in signature else flag for key, flag in flags.items())


def _solve(request: SolveRequest, slots: list[int], original: set[tuple[str, int]], *,
           excluded: tuple[frozenset[PlanKey], ...], distinct_by: DistinctBy,
           deadline: float | None) -> SolveResult:
    cp_model = _load_cp_sat()

    model = cp_model.CpModel()
    context = _model_schedule(model, request, slots, original)
    _exclude_plans(context, excluded, distinct_by)
    stages, preferences = _objective_stages(context, request.objectives)
    if deadline is None:
        deadline = monotonic() + request.time_limit_seconds
    incumbent = None
    proven: set[str] = set()
    for stage in stages:
        target = stage.expression.term
        model.minimize(target)
        if validation_error := model.validate():
            raise SolverExecutionError(validation_error)
        time_left = deadline - monotonic()
        if time_left <= 0:
            break
        solver = cp_model.CpSolver()
        if len(context.assignments) <= 256:
            solver.parameters.num_workers = 1
        solver.parameters.max_time_in_seconds = time_left
        status = solver.solve(model)
        if status == cp_model.INFEASIBLE:
            if incumbent is not None:
                raise SolverExecutionError("a proven objective excluded the preceding feasible solution")
            diagnosis = None if excluded else _diagnose(request, context, deadline)
            return SolveResult("INFEASIBLE", infeasibility=diagnosis)
        if status == cp_model.UNKNOWN:
            break
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            raise SolverExecutionError(f"unexpected solver status: {solver.status_name(status)}")
        incumbent = solver
        if status == cp_model.FEASIBLE:
            break
        proven.add(stage.name)
        model.add(target == solver.value(target))

    if incumbent is None:
        return SolveResult("UNKNOWN")
    chosen = {key for key, variable in context.assignments.items() if incumbent.boolean_value(variable)}
    reference = original & context.available
    hours = []
    for employee in request.employees:
        before = sum((employee.employee_id, hour) in original for hour in slots)
        after = sum((employee.employee_id, hour) in chosen for hour in slots)
        hours.append(EmployeeHours(
            employee.employee_id, employee.fixed_day_hours + before, employee.fixed_day_hours + after,
            employee.fixed_week_hours + before, employee.fixed_week_hours + after,
        ))
    plan = SchedulePlan(
        shifts=_shifts(chosen),
        changes=tuple(
            [ShiftChange(shift, "unavailable") for shift in _shifts(original - reference)]
            + [ShiftChange(shift, "removed") for shift in _shifts(reference - chosen)]
            + [ShiftChange(shift, "added") for shift in _shifts(chosen - original)]
        ),
        hours=tuple(hours),
        objectives=tuple(ObjectiveValue(stage.name, incumbent.value(stage.expression.term),
                                        stage.name in proven, stage.priority) for stage in stages),
        affected_employees=incumbent.value(context.affected_count),
        changed_slots=incumbent.value(context.changed_count),
        wages_before_cents=context.wages_before,
        wages_after_cents=incumbent.value(context.wages_after),
        preferences=tuple(preference.read(incumbent) for preference in preferences),
    )
    return SolveResult("OPTIMAL" if len(proven) == len(stages) else "FEASIBLE", plan)
