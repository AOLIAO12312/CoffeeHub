"""只读查询层：把数据库状态整理成 Web UI 需要的 JSON。"""
from __future__ import annotations

import json
from typing import Any

from . import config
from .db import all_rows, dict_rows, one

OPEN_CASE_STATUSES = ("OPEN", "ANALYZING", "NEGOTIATING", "PARTIALLY_FILLED", "ESCALATED")


def _loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def get_store(db) -> dict[str, Any]:
    row = one(db, "SELECT * FROM store WHERE store_id = ?", (config.DEMO_STORE_ID,))
    return dict(row) if row else {}


def get_period(db) -> dict[str, Any]:
    row = one(db, """SELECT * FROM schedule_period
                     WHERE store_id = ? AND week_start = ?""",
              (config.DEMO_STORE_ID, config.DEMO_WEEK_START))
    return dict(row) if row else {}


def employees_context(db) -> list[dict[str, Any]]:
    rows = all_rows(db, """
        SELECT e.employee_id, e.name, e.employment_type, e.hourly_rate_cents,
               e.weekly_contract_minutes,
               (SELECT group_concat(s.skill_name || ' L' || es.level, ' / ')
                  FROM employee_skill es JOIN skill s ON s.skill_code = es.skill_code
                 WHERE es.employee_id = e.employee_id) AS skill_text
          FROM employee e
         WHERE e.home_store_id = ? AND e.status = 'ACTIVE'
         ORDER BY e.employee_id
    """, (config.DEMO_STORE_ID,))
    return dict_rows(rows)


def shifts_context(db, business_date: str) -> list[dict[str, Any]]:
    rows = all_rows(db, """
        SELECT s.shift_id, s.business_date, s.template_code, s.start_at, s.end_at,
               t.template_name AS name,
               strftime('%H:%M', s.start_at, '+8 hours') AS start_local,
               strftime('%H:%M', s.end_at,   '+8 hours') AS end_local
          FROM shift s
          JOIN shift_template t
            ON t.store_id = s.store_id AND t.template_code = s.template_code
         WHERE s.store_id = ? AND s.business_date = ?
         ORDER BY s.start_at
    """, (config.DEMO_STORE_ID, business_date))
    return dict_rows(rows)


def build_llm_context(db, business_date: str | None = None) -> dict[str, Any]:
    business_date = business_date or config.DEMO_BUSINESS_DATE
    return {
        "store": get_store(db),
        "period": get_period(db),
        "business_date": business_date,
        "employees": employees_context(db),
        "shifts": shifts_context(db, business_date),
    }


def _parse_score(detail: str | None) -> dict[str, Any] | None:
    return _loads(detail, None)


def _build_day_shifts(db, store_id: str, business_date: str) -> list[dict[str, Any]]:
    """构建某一天的全部班次（含排班与岗位覆盖），供 Web 端按天切换。"""
    shift_rows = all_rows(db, """
        SELECT s.shift_id, s.business_date, s.template_code, s.start_at, s.end_at,
               s.traffic_level, s.break_minutes,
               t.template_name,
               strftime('%H:%M', s.start_at, '+8 hours') AS start_local,
               strftime('%H:%M', s.end_at,   '+8 hours') AS end_local
          FROM shift s JOIN shift_template t
            ON t.store_id = s.store_id AND t.template_code = s.template_code
         WHERE s.store_id = ? AND s.business_date = ?
         ORDER BY s.start_at
    """, (store_id, business_date))
    shifts: list[dict[str, Any]] = []
    for shift_row in shift_rows:
        shift = dict(shift_row)
        assignments = all_rows(db, """
            SELECT a.assignment_id, a.employee_id, e.name, e.employment_type,
                   a.segment_start AS planned_start_at, a.segment_end AS planned_end_at,
                   CASE WHEN a.segment_start = a.planned_start_at AND a.segment_end = a.planned_end_at
                        THEN a.planned_minutes
                        ELSE CAST(ROUND((julianday(a.segment_end) - julianday(a.segment_start)) * 1440) AS INTEGER)
                   END AS planned_minutes,
                   a.hourly_rate_cents_snapshot, a.status, a.source,
                   a.on_leave,
                   strftime('%H:%M', a.segment_start, '+8 hours') AS start_local,
                   strftime('%H:%M', a.segment_end,   '+8 hours') AS end_local
              FROM v_assignment_presence a JOIN employee e ON e.employee_id = a.employee_id
             WHERE a.shift_id = ?
             ORDER BY a.assignment_id, a.segment_start
        """, (shift["shift_id"],))
        requirements = all_rows(db, """
            SELECT requirement_id, role_label, skill_code, min_count, covered_count, gap_count
              FROM v_shift_requirement_coverage
             WHERE shift_id = ?
             ORDER BY requirement_id
        """, (shift["shift_id"],))
        shift["gap_segments"] = [dict(row) for row in all_rows(db, """
            SELECT role_label, segment_start, segment_end, gap_count
              FROM v_requirement_coverage_segments
             WHERE shift_id = ? AND gap_count > 0
             ORDER BY segment_start, requirement_id
        """, (shift["shift_id"],))]
        shift["assignments"] = dict_rows(assignments)
        shift["requirements"] = dict_rows(requirements)
        shift["gap_count"] = sum(int(r["gap_count"] or 0) for r in requirements)
        shifts.append(shift)
    return shifts


def dashboard(db) -> dict[str, Any]:
    store = get_store(db)
    period = get_period(db)
    period_id = period.get("period_id")
    day_start = config.local_to_utc(config.DEMO_BUSINESS_DATE, "00:00")
    day_end = config.local_to_utc(config.DEMO_BUSINESS_DATE, "23:59")

    cost_row = one(db, "SELECT * FROM v_schedule_cost WHERE period_id = ?", (period_id,)) if period_id else None
    cost = dict(cost_row) if cost_row else {
        "total_minutes": 0, "overtime_minutes": 0, "total_cost_cents": 0, "employee_count": 0,
    }

    employee_rows = all_rows(db, """
        SELECT e.employee_id, e.name, e.employment_type, e.hourly_rate_cents,
               e.weekly_contract_minutes,
               (SELECT group_concat(s.skill_name || ' L' || es.level, ' / ')
                  FROM employee_skill es JOIN skill s ON s.skill_code = es.skill_code
                 WHERE es.employee_id = e.employee_id) AS skill_text,
               (SELECT COUNT(*) FROM leave_request lr
                 WHERE lr.employee_id = e.employee_id AND lr.status = 'APPROVED'
                   AND lr.start_at < ? AND lr.end_at > ?) AS on_leave_today,
               COALESCE(w.assigned_minutes, 0)    AS assigned_minutes,
               COALESCE(w.overtime_minutes, 0)    AS overtime_minutes,
               COALESCE(w.weekly_cap_minutes, 0)  AS weekly_cap_minutes,
               COALESCE(w.weekly_regular_minutes, 0) AS weekly_regular_minutes,
               COALESCE(w.headroom_minutes, 0)    AS headroom_minutes,
               COALESCE(w.estimated_cost_cents, 0) AS estimated_cost_cents
          FROM employee e
          JOIN workload_policy wp ON wp.employment_type = e.employment_type
          LEFT JOIN v_employee_week_total w
                 ON w.employee_id = e.employee_id AND w.week_start = ?
         WHERE e.home_store_id = ? AND e.status = 'ACTIVE'
         ORDER BY e.employment_type, e.employee_id
    """, (day_end, day_start, config.DEMO_WEEK_START, config.DEMO_STORE_ID))
    employees = dict_rows(employee_rows)

    week_rows = all_rows(db, """
        SELECT s.business_date, s.template_code,
               COUNT(a.assignment_id) AS staffed
          FROM shift s
          LEFT JOIN assignment a
                 ON a.shift_id = s.shift_id AND a.status IN ('PLANNED','CONFIRMED')
                AND NOT EXISTS (SELECT 1 FROM leave_request lr
                                 WHERE lr.employee_id = a.employee_id
                                   AND lr.status = 'APPROVED'
                                   AND a.planned_start_at < lr.end_at
                                   AND a.planned_end_at > lr.start_at)
         WHERE s.store_id = ? AND s.period_id = ?
         GROUP BY s.business_date, s.template_code
    """, (config.DEMO_STORE_ID, period_id))
    week_board = dict_rows(week_rows)
    week_dates = sorted({row["business_date"] for row in week_board})
    if config.DEMO_BUSINESS_DATE not in week_dates:
        week_dates.append(config.DEMO_BUSINESS_DATE)
        week_dates.sort()
    shifts_by_date = {
        date_text: _build_day_shifts(db, config.DEMO_STORE_ID, date_text)
        for date_text in week_dates
    }
    shifts = shifts_by_date.get(config.DEMO_BUSINESS_DATE, [])

    case_rows = all_rows(db, """
        SELECT rc.case_id, rc.event_id, rc.leave_id, rc.store_id, rc.business_date,
               rc.status, rc.strategy, rc.summary, rc.opened_at, rc.closed_at,
               ce.raw_text AS event_text, ce.event_type,
               (SELECT COUNT(*) FROM coverage_gap g WHERE g.case_id = rc.case_id) AS gap_total,
               (SELECT COUNT(*) FROM coverage_gap g
                 WHERE g.case_id = rc.case_id AND g.status != 'FILLED') AS gap_open,
               (SELECT COUNT(*) FROM candidate_option o
                  JOIN coverage_gap g ON g.gap_id = o.gap_id
                 WHERE g.case_id = rc.case_id AND o.eligibility = 'ELIGIBLE') AS candidate_total
          FROM replacement_case rc
          JOIN change_event ce ON ce.event_id = rc.event_id
         ORDER BY rc.case_id DESC
         LIMIT 10
    """)
    cases = []
    for row in case_rows:
        row = dict(row)
        row["is_open"] = row["status"] in OPEN_CASE_STATUSES
        cases.append(row)

    latest_case_id = cases[0]["case_id"] if cases else None
    latest_case = case_detail(db, latest_case_id) if latest_case_id else None
    latest_change = change_detail(db, latest_change_id(db))
    open_case_count = sum(1 for c in cases if c["is_open"])

    plan_rows = all_rows(db, """
        SELECT p.plan_id, p.case_id, p.plan_type, p.severity, p.status,
               p.cost_estimate_cents, p.created_at, p.approval_id,
               a.status AS approval_status
          FROM emergency_plan p
          LEFT JOIN approval a ON a.approval_id = p.approval_id
         ORDER BY p.plan_id DESC
         LIMIT 5
    """)
    plans = dict_rows(plan_rows)

    audit = dict_rows(all_rows(db, """
        SELECT log_id, correlation_id, actor_type, actor_id, action,
               entity_type, entity_id, before_json, after_json, created_at
          FROM audit_log
         ORDER BY log_id DESC
         LIMIT 16
    """))
    for item in audit:
        before_raw = item.pop("before_json", None)
        after_raw = item.pop("after_json", None)
        item["before"] = _loads(before_raw) if before_raw else None
        item["after"] = _loads(after_raw) if after_raw else None

    runs = dict_rows(all_rows(db, """
        SELECT run_id, event_id, case_id, goal, status, model, summary,
               correlation_id, started_at, finished_at
          FROM agent_run
         ORDER BY run_id DESC
         LIMIT 6
    """))
    for run in runs:
        run["steps"] = dict_rows(all_rows(db, """
            SELECT step_id, seq, step_type, tool_name, input_json, output_json,
                   status, latency_ms, created_at
              FROM agent_step WHERE run_id = ? ORDER BY seq
        """, (run["run_id"],)))
        for step in run["steps"]:
            step["input"] = _loads(step.pop("input_json", None))
            step["output"] = _loads(step.pop("output_json", None))

    budget = store.get("weekly_labor_budget_cents") or 0
    total_cost = int(cost.get("total_cost_cents") or 0)
    return {
        "store": store,
        "period": period,
        "business_date": config.DEMO_BUSINESS_DATE,
        "cost": cost,
        "budget": {
            "cents": budget,
            "used_pct": round(total_cost / budget * 100, 1) if budget else None,
            "remaining_cents": max(0, budget - total_cost),
        },
        "employees": employees,
        "shifts": shifts,
        "shifts_by_date": shifts_by_date,
        "week_dates": week_dates,
        "week_board": week_board,
        "cases": cases,
        "latest_case_id": latest_case_id,
        "latest_case": latest_case,
        "latest_change": latest_change,
        "open_case_count": open_case_count,
        "plans": plans,
        "audit": audit,
        "runs": runs,
        "rules": dict_rows(all_rows(db, """
            SELECT rule_code, rule_name, category, severity, statement, citation
              FROM compliance_rule WHERE enabled = 1 ORDER BY rule_code
        """)),
        "llm": {"enabled": False, "model": "", "base_url": "", "last_error": None},
    }


def events_overview(db) -> list[dict[str, Any]]:
    """请假/变动事件列表（左侧列表用），附带待协商、变更单、预案与运行摘要。"""
    rows = all_rows(db, """
        SELECT ce.event_id, ce.event_type, ce.channel, ce.raw_text,
               ce.status AS event_status, ce.occurred_at, ce.correlation_id,
               ce.employee_id, emp.name AS employee_name, emp.employment_type,
               lr.leave_id, lr.leave_type, lr.status AS leave_status,
               lr.start_at AS leave_start_at, lr.end_at AS leave_end_at,
               rc.case_id, rc.business_date, rc.status AS case_status,
               rc.strategy, rc.summary, rc.opened_at, rc.closed_at,
               (SELECT COUNT(*) FROM coverage_gap g WHERE g.case_id = rc.case_id) AS gap_total,
               (SELECT COUNT(*) FROM coverage_gap g
                 WHERE g.case_id = rc.case_id AND g.status <> 'FILLED') AS gap_open,
               (SELECT COUNT(*) FROM candidate_option o
                  JOIN coverage_gap g ON g.gap_id = o.gap_id
                 WHERE g.case_id = rc.case_id AND o.eligibility = 'ELIGIBLE') AS eligible_total
          FROM change_event ce
          LEFT JOIN employee emp ON emp.employee_id = ce.employee_id
          LEFT JOIN leave_request lr ON lr.event_id = ce.event_id
          LEFT JOIN replacement_case rc ON rc.event_id = ce.event_id
         ORDER BY ce.event_id DESC
    """)
    result: list[dict[str, Any]] = []
    for row in dict_rows(rows):
        case_id = row.get("case_id")
        row["pending"] = None
        row["change"] = None
        row["plan"] = None
        row["run"] = None
        if case_id:
            pending = one(db, """
                SELECT n.negotiation_id, n.option_id, o.employee_id, e.name AS employee_name,
                       o.rank_no, n.sent_at
                  FROM negotiation n
                  JOIN candidate_option o ON o.option_id = n.option_id
                  JOIN employee e ON e.employee_id = o.employee_id
                 WHERE n.status = 'SENT'
                   AND o.gap_id IN (SELECT gap_id FROM coverage_gap WHERE case_id = ?)
                 ORDER BY n.negotiation_id DESC
                 LIMIT 1
            """, (case_id,))
            row["pending"] = dict(pending) if pending else None

            change = one(db, """
                SELECT change_id, status, title, cost_delta_cents, cost_before_cents,
                       cost_after_cents, minutes_delta
                  FROM schedule_change WHERE case_id = ?
                 ORDER BY change_id DESC LIMIT 1
            """, (case_id,))
            row["change"] = dict(change) if change else None

            plan = one(db, """
                SELECT p.plan_id, p.plan_type, p.severity, p.status, p.cost_estimate_cents,
                       p.approval_id, a.status AS approval_status
                  FROM emergency_plan p
                  LEFT JOIN approval a ON a.approval_id = p.approval_id
                 WHERE p.case_id = ?
                 ORDER BY p.plan_id DESC LIMIT 1
            """, (case_id,))
            row["plan"] = dict(plan) if plan else None

            run = one(db, """
                SELECT run_id, status, summary, started_at, finished_at
                  FROM agent_run WHERE case_id = ?
                 ORDER BY run_id DESC LIMIT 1
            """, (case_id,))
            row["run"] = dict(run) if run else None
        result.append(row)
    return result


def latest_change_id(db) -> int | None:
    row = one(db, "SELECT MAX(change_id) AS change_id FROM schedule_change"
                  " WHERE status = 'APPLIED'")
    return row["change_id"] if row else None


def case_detail(db, case_id: int | None) -> dict[str, Any] | None:
    if not case_id:
        return None
    case = one(db, """
        SELECT rc.*, ce.raw_text AS event_text, ce.event_type, ce.channel,
               ce.payload_json, ce.idempotency_key,
               lr.leave_type, lr.reason_text AS leave_reason, lr.status AS leave_status,
               lr.start_at AS leave_start_at, lr.end_at AS leave_end_at
          FROM replacement_case rc
          JOIN change_event ce ON ce.event_id = rc.event_id
          LEFT JOIN leave_request lr ON lr.leave_id = rc.leave_id
         WHERE rc.case_id = ?
    """, (case_id,))
    if not case:
        return None
    case = dict(case)
    case["payload"] = _loads(case.pop("payload_json", None))
    case["ranking_profile"] = _loads(case.pop("ranking_profile_json", None))

    gaps = all_rows(db, """
        SELECT g.gap_id, g.requirement_id, g.shift_id, g.gap_count, g.gap_minutes,
               g.covered_minutes, g.window_start_at, g.window_end_at, g.status,
               r.role_label, r.skill_code, r.min_count,
               strftime('%H:%M', g.window_start_at, '+8 hours') AS start_local,
               strftime('%H:%M', g.window_end_at,   '+8 hours') AS end_local
          FROM coverage_gap g
          JOIN shift_requirement r ON r.requirement_id = g.requirement_id
         WHERE g.case_id = ?
         ORDER BY g.seq
    """, (case_id,))
    case["gaps"] = dict_rows(gaps)

    options = all_rows(db, """
        SELECT o.option_id, o.gap_id, o.employee_id, e.name, e.employment_type,
               o.rank_no, o.total_score, o.score_detail_json, o.eligibility,
               o.blocked_rule_code, o.block_reason, o.coverage_start_at,
               o.coverage_end_at, o.coverage_minutes, o.cost_estimate_cents,
               o.status, o.reason_text
          FROM candidate_option o
          JOIN employee e ON e.employee_id = o.employee_id
         WHERE o.gap_id IN (SELECT gap_id FROM coverage_gap WHERE case_id = ?)
         ORDER BY o.gap_id, o.rank_no
    """, (case_id,))
    case["candidates"] = dict_rows(options)
    for option in case["candidates"]:
        option["score_detail"] = _parse_score(option.pop("score_detail_json", None))

    negotiations = all_rows(db, """
        SELECT n.negotiation_id, n.option_id, n.round_no, n.channel, n.status,
               n.request_text, n.reply_text, n.decline_reason_code,
               n.decline_reason_text, n.sent_at, n.replied_at, n.expires_at,
               o.employee_id, o.status AS option_status, o.rank_no,
               e.name AS employee_name
          FROM negotiation n
          JOIN candidate_option o ON o.option_id = n.option_id
          JOIN employee e ON e.employee_id = o.employee_id
         WHERE o.gap_id IN (SELECT gap_id FROM coverage_gap WHERE case_id = ?)
         ORDER BY n.negotiation_id DESC
    """, (case_id,))
    case["negotiations"] = dict_rows(negotiations)

    pending = one(db, """
        SELECT n.negotiation_id, n.option_id, n.sent_at, n.expires_at, n.request_text,
               o.employee_id, o.rank_no, o.coverage_minutes, o.cost_estimate_cents,
               e.name AS employee_name
          FROM negotiation n
          JOIN candidate_option o ON o.option_id = n.option_id
          JOIN employee e ON e.employee_id = o.employee_id
         WHERE n.status = 'SENT'
           AND o.gap_id IN (SELECT gap_id FROM coverage_gap WHERE case_id = ?)
         ORDER BY n.negotiation_id DESC
         LIMIT 1
    """, (case_id,))
    case["pending"] = dict(pending) if pending else None

    change = one(db, """SELECT * FROM schedule_change
                        WHERE case_id = ? ORDER BY change_id DESC LIMIT 1""", (case_id,))
    case["change"] = change_detail(db, change["change_id"]) if change else None

    plan = one(db, """SELECT * FROM emergency_plan
                      WHERE case_id = ? ORDER BY plan_id DESC LIMIT 1""", (case_id,))
    case["plan"] = plan_detail(db, plan["plan_id"]) if plan else None

    run = one(db, """SELECT * FROM agent_run
                     WHERE case_id = ? ORDER BY run_id DESC LIMIT 1""", (case_id,))
    if run:
        run = dict(run)
        run["steps"] = dict_rows(all_rows(db, """
            SELECT step_id, seq, step_type, tool_name, input_json, output_json,
                   status, latency_ms, created_at
              FROM agent_step WHERE run_id = ? ORDER BY seq
        """, (run["run_id"],)))
        for step in run["steps"]:
            step["input"] = _loads(step.pop("input_json", None))
            step["output"] = _loads(step.pop("output_json", None))
        case["run"] = run
    else:
        case["run"] = None
    return case


def change_detail(db, change_id: int | None) -> dict[str, Any] | None:
    if not change_id:
        return None
    change = one(db, "SELECT * FROM schedule_change WHERE change_id = ?", (change_id,))
    if not change:
        return None
    result = dict(change)
    result["basis"] = _loads(result.pop("basis_json", None))
    items = all_rows(db, """
        SELECT ci.*, e.name AS employee_name, s.business_date
          FROM change_item ci
          JOIN employee e ON e.employee_id = ci.employee_id
          JOIN shift s ON s.shift_id = ci.shift_id
         WHERE ci.change_id = ? ORDER BY ci.item_id
    """, (change_id,))
    result["items"] = dict_rows(items)
    for item in result["items"]:
        item["before"] = _loads(item.pop("before_json", None))
        item["after"] = _loads(item.pop("after_json", None))
    return result


def plan_detail(db, plan_id: int | None) -> dict[str, Any] | None:
    if not plan_id:
        return None
    plan = one(db, "SELECT * FROM emergency_plan WHERE plan_id = ?", (plan_id,))
    if not plan:
        return None
    result = dict(plan)
    result["shortage"] = _loads(result.pop("shortage_json", None))
    result["actions"] = _loads(result.pop("actions_json", None))
    approval = one(db, "SELECT * FROM approval WHERE approval_id = ?", (result.get("approval_id"),))
    result["approval"] = dict(approval) if approval else None
    loans = all_rows(db, """
        SELECT l.*, e.name AS employee_name,
               fs.store_name AS from_store_name, ts.store_name AS to_store_name
          FROM inter_store_loan l
          JOIN employee e ON e.employee_id = l.employee_id
          JOIN store fs ON fs.store_id = l.from_store_id
          JOIN store ts ON ts.store_id = l.to_store_id
         WHERE l.plan_id = ? ORDER BY l.loan_id
    """, (plan_id,))
    result["loans"] = dict_rows(loans)
    return result
