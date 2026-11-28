"""排班规则、候选硬过滤与评分模型（工具层的“确定性大脑”）。"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from . import config
from .solver_adapter import rank_single_gap

CANDIDATE_SQL = """
WITH requested_gap AS (
    SELECT gap_id, case_id, gap_minutes, gap_count, shift_id, requirement_id,
           COALESCE(:window_start_at, window_start_at) AS window_start_at,
           COALESCE(:window_end_at, window_end_at) AS window_end_at
      FROM coverage_gap WHERE gap_id = :gap_id
), g AS (
    SELECT gap.gap_id, gap.case_id, gap.gap_minutes, gap.gap_count,
           gap.window_start_at, gap.window_end_at,
           s.shift_id, s.store_id, s.business_date,
           sp.period_id, sp.week_start,
           r.requirement_id, r.skill_code, r.min_skill_level,
           r.require_certified, r.employment_type,
           CAST(strftime('%w', s.business_date) AS INTEGER) AS raw_weekday,
           CAST(ROUND((julianday(gap.window_end_at) - julianday(gap.window_start_at)) * 1440) AS INTEGER)
               AS window_minutes
    FROM requested_gap gap
    JOIN shift s             ON s.shift_id = gap.shift_id
    JOIN schedule_period sp  ON sp.period_id = s.period_id
    JOIN shift_requirement r ON r.requirement_id = gap.requirement_id
),
cand AS (
    SELECT
        e.employee_id, e.name, e.employment_type, e.hourly_rate_cents,
           g.gap_id, g.period_id, g.store_id, g.business_date, g.window_minutes, g.gap_count,
        g.window_start_at, g.window_end_at,
        strftime('%H:%M', g.window_start_at, '+8 hours') AS local_start,
        strftime('%H:%M', g.window_end_at,   '+8 hours') AS local_end,
        (CASE WHEN g.raw_weekday = 0 THEN 7 ELSE g.raw_weekday END) AS iso_weekday,
        (g.skill_code IS NULL OR EXISTS (
            SELECT 1 FROM employee_skill es
             WHERE es.employee_id = e.employee_id
               AND es.skill_code = g.skill_code
               AND es.level >= COALESCE(g.min_skill_level, 1)
               AND (g.require_certified = 0
                    OR (es.certified = 1
                        AND (es.cert_expires_on IS NULL
                             OR es.cert_expires_on >= g.business_date)))
        )) AS meets_skill,
        (g.employment_type IS NULL OR e.employment_type = g.employment_type)
            AS meets_employment_type,
        (SELECT MAX(es.level)
           FROM employee_skill es
          WHERE es.employee_id = e.employee_id
            AND es.skill_code = g.skill_code
            AND es.level >= COALESCE(g.min_skill_level, 1)
            AND (g.require_certified = 0
                 OR (es.certified = 1
                     AND (es.cert_expires_on IS NULL
                          OR es.cert_expires_on >= g.business_date)))) AS skill_level,
        EXISTS (SELECT 1 FROM leave_request lr
                 WHERE lr.employee_id = e.employee_id
                   AND lr.status = 'APPROVED'
                   AND lr.start_at < g.window_end_at
                   AND lr.end_at > g.window_start_at) AS on_leave,
        EXISTS (SELECT 1 FROM assignment a
                 WHERE a.employee_id = e.employee_id
                   AND a.status IN ('PLANNED', 'CONFIRMED')
                   AND a.shift_id = g.shift_id) AS on_shift,
        EXISTS (SELECT 1 FROM assignment a
                  JOIN shift s2 ON s2.shift_id = a.shift_id
                 WHERE a.employee_id = e.employee_id
                   AND a.status IN ('PLANNED', 'CONFIRMED')
                   AND a.shift_id <> g.shift_id
                   AND a.planned_start_at < g.window_end_at
                   AND a.planned_end_at > g.window_start_at) AS overlap_other_shift,
        COALESCE(w.assigned_minutes, 0)                       AS weekly_minutes,
        COALESCE(w.weekly_cap_minutes, wp.weekly_cap_minutes) AS weekly_cap_minutes,
        COALESCE(w.overtime_minutes, 0)                       AS overtime_minutes,
        COALESCE(w.weekly_regular_minutes, wp.weekly_regular_minutes) AS weekly_regular_minutes,
        wp.daily_cap_minutes,
        wp.min_rest_minutes,
        wp.overtime_multiplier,
        COALESCE((SELECT SUM(a.planned_minutes)
                    FROM assignment a
                    JOIN shift s2 ON s2.shift_id = a.shift_id
                   WHERE a.employee_id = e.employee_id
                     AND a.status IN ('PLANNED', 'CONFIRMED')
                     AND s2.business_date = g.business_date), 0) AS daily_minutes,
        (SELECT MAX(a.planned_end_at)
           FROM assignment a
           JOIN shift s2 ON s2.shift_id = a.shift_id
          WHERE a.employee_id = e.employee_id
            AND a.status IN ('PLANNED', 'CONFIRMED')
            AND s2.business_date < g.business_date) AS prev_end_at,
        (SELECT MIN(a.planned_start_at)
           FROM assignment a
           JOIN shift s2 ON s2.shift_id = a.shift_id
          WHERE a.employee_id = e.employee_id
            AND a.status IN ('PLANNED', 'CONFIRMED')
            AND s2.business_date > g.business_date) AS next_start_at,
        CASE
          WHEN e.employment_type = 'FULL_TIME' THEN
            NOT EXISTS (
                SELECT 1 FROM availability av
                 WHERE av.employee_id = e.employee_id
                   AND av.availability_type = 'UNAVAILABLE'
                   AND (av.weekday = (CASE WHEN g.raw_weekday = 0 THEN 7 ELSE g.raw_weekday END)
                        OR av.specific_date = g.business_date)
                   AND av.start_time < strftime('%H:%M', g.window_end_at, '+8 hours')
                   AND av.end_time > strftime('%H:%M', g.window_start_at, '+8 hours'))
          ELSE
            EXISTS (
                SELECT 1 FROM availability av
                 WHERE av.employee_id = e.employee_id
                   AND av.availability_type IN ('AVAILABLE', 'PREFERRED')
                   AND (av.weekday = (CASE WHEN g.raw_weekday = 0 THEN 7 ELSE g.raw_weekday END)
                        OR av.specific_date = g.business_date)
                   AND av.start_time <= strftime('%H:%M', g.window_start_at, '+8 hours')
                   AND av.end_time >= strftime('%H:%M', g.window_end_at, '+8 hours'))
            AND NOT EXISTS (
                SELECT 1 FROM availability av
                 WHERE av.employee_id = e.employee_id
                   AND av.availability_type = 'UNAVAILABLE'
                   AND (av.weekday = (CASE WHEN g.raw_weekday = 0 THEN 7 ELSE g.raw_weekday END)
                        OR av.specific_date = g.business_date)
                   AND av.start_time < strftime('%H:%M', g.window_end_at, '+8 hours')
                   AND av.end_time > strftime('%H:%M', g.window_start_at, '+8 hours'))
        END AS availability_ok
    FROM employee e
    CROSS JOIN g
    LEFT JOIN workload_policy wp ON wp.employment_type = e.employment_type
    LEFT JOIN v_employee_week_total w
           ON w.employee_id = e.employee_id AND w.week_start = g.week_start
    WHERE e.home_store_id = g.store_id
      AND e.status = 'ACTIVE'
)
SELECT * FROM cand ORDER BY employee_id;
"""


def _iso_weekday(business_date: str) -> int:
    return datetime.strptime(business_date, "%Y-%m-%d").isoweekday()


def candidate_rows(db, gap_id: int, start_at: str | None = None,
                   end_at: str | None = None) -> list[dict[str, Any]]:
    params = {"gap_id": gap_id, "window_start_at": start_at, "window_end_at": end_at}
    rows = [dict(r) for r in db.execute(CANDIDATE_SQL, params).fetchall()]
    for row in rows:
        row["iso_weekday"] = _iso_weekday(row["business_date"])
    return rows


def ts(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")


def rest_ok(row: dict[str, Any]) -> bool:
    min_rest = row["min_rest_minutes"]
    if row.get("prev_end_at"):
        if (ts(row["window_start_at"]) - ts(row["prev_end_at"])).total_seconds() / 60 < min_rest:
            return False
    if row.get("next_start_at"):
        if (ts(row["next_start_at"]) - ts(row["window_end_at"])).total_seconds() / 60 < min_rest:
            return False
    return True


def marginal_cost_from(rate: int, weekly: int, add: int, regular: int, mult: float) -> int:
    def parts(total: int) -> tuple[int, int]:
        total = max(0, total)
        return min(total, regular), max(0, total - regular)

    reg_before, ot_before = parts(weekly)
    reg_after, ot_after = parts(weekly + add)
    cents = ((reg_after - reg_before) * rate + (ot_after - ot_before) * rate * mult) / 60.0
    return int(round(cents))


def marginal_cost_cents(row: dict[str, Any], add_minutes: int | None = None) -> int:
    add = row["window_minutes"] if add_minutes is None else add_minutes
    return marginal_cost_from(
        row["hourly_rate_cents"], row["weekly_minutes"], add,
        row["weekly_regular_minutes"], row["overtime_multiplier"],
    )


def judge_candidate(row: dict[str, Any]) -> tuple[str, str | None, str]:
    add = row["window_minutes"]
    if row["on_leave"]:
        return "BLOCKED", "R-LEAVE-PRIORITY", "窗口内有已批准请假"
    if row["on_shift"]:
        return "BLOCKED", "R-ASSIGN-CONFLICT", "已在目标班次"
    if row["overlap_other_shift"]:
        return "BLOCKED", "R-ASSIGN-CONFLICT", "与既有班次时间冲突"
    if not row["meets_employment_type"] or not row["meets_skill"]:
        return "BLOCKED", "R-STAFF-QUALIFICATION", "技能/证书或雇佣类型不满足岗位需求"
    if row["weekly_minutes"] + add > row["weekly_cap_minutes"]:
        return ("BLOCKED", "R-LABOR-WEEKLY-CAP",
                f"本周已排 {row['weekly_minutes']}min，+{add}min="
                f"{row['weekly_minutes'] + add}min > 上限 {row['weekly_cap_minutes']}min")
    if row["daily_minutes"] + add > row["daily_cap_minutes"]:
        return "BLOCKED", "R-LABOR-WEEKLY-CAP", "当日累计工时超过日上限"
    if not row["availability_ok"]:
        return "BLOCKED", "R-AVAILABILITY", "可用时间窗口不覆盖班次"
    if not rest_ok(row):
        return "BLOCKED", "R-LABOR-REST", "与前后班次间隔不足 11 小时"
    return "ELIGIBLE", None, "硬约束全部通过"


def score_candidate(row: dict[str, Any], weights: dict[str, float], min_cost: int) -> tuple[float, dict[str, Any], int]:
    add = row["window_minutes"]
    cap = row["weekly_cap_minutes"] or 1
    weekly_after = row["weekly_minutes"] + add
    headroom = max(0, cap - weekly_after)
    cost = marginal_cost_cents(row, add)
    scores = {
        "skill_match": float(weights["skill_match"]),
        "availability": float(weights["availability"]),
        "hours_headroom": round(weights["hours_headroom"] * headroom / cap, 2),
        "cost_efficiency": round(weights["cost_efficiency"] * (min_cost / cost), 2) if cost else float(weights["cost_efficiency"]),
        "reliability": float(weights["reliability"]),
        "fairness": float(weights["fairness"]),
    }
    total = round(sum(scores.values()), 2)
    detail = {
        "weights": weights,
        "scores": scores,
        "week_minutes_before": row["weekly_minutes"],
        "add_minutes": add,
        "week_minutes_after": weekly_after,
        "weekly_cap_minutes": row["weekly_cap_minutes"],
        "weekly_regular_minutes": row["weekly_regular_minutes"],
        "marginal_cost_cents": cost,
    }
    return total, detail, cost


def evaluate_gap(db, gap_id: int, weights: dict[str, float]) -> tuple[list[dict], list[dict]]:
    """对缺口做硬过滤 + 评分（不落库），返回 (eligible, blocked)。"""
    rows = candidate_rows(db, gap_id)
    for row in rows:
        eligibility, rule, reason = judge_candidate(row)
        row["eligibility"] = eligibility
        row["blocked_rule_code"] = rule
        row["reason"] = reason

    eligible = [r for r in rows if r["eligibility"] == "ELIGIBLE"]
    costs = {r["employee_id"]: marginal_cost_cents(r) for r in eligible}
    min_cost = min(costs.values()) if costs else 0
    for row in eligible:
        total, detail, cost = score_candidate(row, weights, min_cost)
        row["total_score"] = total
        row["score_detail"] = detail
        row["cost_estimate_cents"] = cost
    if (eligible and eligible[0]["gap_count"] == 1
            and eligible[0]["window_minutes"] % config.PLANNING_SLOT_MINUTES == 0
            and eligible[0]["window_minutes"] >= config.MIN_REPLACEMENT_HOURS * 60):
        eligible = rank_single_gap(eligible)
    else:
        eligible.sort(key=lambda r: (-r["total_score"], r["cost_estimate_cents"], r["employee_id"]))

    blocked = [r for r in rows if r["eligibility"] == "BLOCKED"]
    return eligible, blocked
