"""排班智能体编排：事件解析 → 缺口 → 候选 → 协商 → 变更 / 兜底审批。"""
from __future__ import annotations

import hashlib
import json
import re
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config, relay, repo, rules
from .db import connect, json_text, one
from .llm import LLMError, llm


class AgentError(RuntimeError):
    pass


MANAGER_ID = "MGR-NS-01"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _add_minutes(iso_utc: str, minutes: int) -> str:
    dt = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (dt + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _correlation() -> str:
    return "corr-" + uuid.uuid4().hex[:10]


def _idem(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:24]


def _minutes_between(start_at: str, end_at: str) -> int:
    return int(round((
        datetime.strptime(end_at, "%Y-%m-%dT%H:%M:%SZ")
        - datetime.strptime(start_at, "%Y-%m-%dT%H:%M:%SZ")
    ).total_seconds() / 60))


def _weights(db) -> dict[str, float]:
    row = one(db, "SELECT config_value FROM config_item WHERE config_key = 'ranking_weights'")
    if not row:
        return {"skill_match": 25, "availability": 20, "hours_headroom": 15,
                "cost_efficiency": 20, "reliability": 10, "fairness": 10}
    return json.loads(row["config_value"])


def _audit(db, correlation: str, action: str, entity_type: str, entity_id: Any,
           before: Any = None, after: Any = None, actor_type: str = "AGENT") -> None:
    db.execute("""
        INSERT INTO audit_log
            (correlation_id, actor_type, actor_id, action, entity_type, entity_id,
             before_json, after_json)
        VALUES (?, ?, 'agent-scheduler', ?, ?, ?, ?, ?)
    """, (correlation, actor_type, action, entity_type, str(entity_id),
          json_text(before) if before is not None else None,
          json_text(after) if after is not None else None))


def _start_run(db, event_id: int | None, case_id: int | None, goal: str,
               correlation: str) -> int:
    return db.execute("""
        INSERT INTO agent_run (event_id, case_id, goal, status, model, correlation_id,
                               started_at)
        VALUES (?, ?, ?, 'RUNNING', ?, ?, ?)
    """, (event_id, case_id, goal, llm.model if llm.available else "rule-fallback",
          correlation, _now())).lastrowid


def _step(db, run_id: int, step_type: str, tool: str | None, inp: Any, outp: Any,
          status: str = "OK", latency_ms: int | None = None) -> None:
    seq = db.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM agent_step WHERE run_id = ?",
                     (run_id,)).fetchone()["s"]
    db.execute("""
        INSERT INTO agent_step
            (run_id, seq, step_type, tool_name, input_json, output_json, status,
             latency_ms, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (run_id, seq, step_type, tool, json_text(inp), json_text(outp), status,
          latency_ms, _now()))


def _finish_run(db, run_id: int, status: str, summary: str) -> None:
    db.execute("""
        UPDATE agent_run SET status = ?, summary = ?, finished_at = ? WHERE run_id = ?
    """, (status, summary, _now(), run_id))


def _run_id_for_case(db, case_id: int) -> int | None:
    row = one(db, "SELECT run_id FROM agent_run WHERE case_id = ? ORDER BY run_id DESC LIMIT 1",
              (case_id,))
    return row["run_id"] if row else None


def _period_id(db, store_id: str) -> int:
    row = one(db, "SELECT period_id FROM schedule_period WHERE store_id = ? AND week_start = ?",
              (store_id, config.DEMO_WEEK_START))
    if not row:
        raise AgentError("排班周不存在")
    return row["period_id"]


def _schedule_cost(db, period_id: int) -> dict[str, int]:
    row = one(db, "SELECT * FROM v_schedule_cost WHERE period_id = ?", (period_id,))
    if not row:
        return {"total_minutes": 0, "total_cost_cents": 0}
    return {"total_minutes": int(row["total_minutes"] or 0),
            "total_cost_cents": int(row["total_cost_cents"] or 0)}


def _employee_period_cost(db, period_id: int, employee_id: str) -> int:
    row = one(db, """SELECT COALESCE(SUM(estimated_cost_cents), 0) AS cost
                       FROM v_employee_week_load WHERE period_id = ? AND employee_id = ?""",
              (period_id, employee_id))
    return row["cost"]


def _weekly_load(db, employee_id: str) -> dict[str, Any] | None:
    row = one(db, """
        SELECT * FROM v_employee_week_total
         WHERE employee_id = ? AND week_start = ?
    """, (employee_id, config.DEMO_WEEK_START))
    if row:
        return dict(row)
    # 本周完全没有排班时，视图里没有行；用员工档案 + 工时策略补一条 0 负荷记录
    fallback = one(db, """
        SELECT e.employee_id, e.name, e.employment_type, e.hourly_rate_cents,
               0 AS assigned_minutes, 0 AS overtime_minutes,
               wp.weekly_regular_minutes, wp.weekly_cap_minutes,
               wp.weekly_cap_minutes AS headroom_minutes,
               wp.overtime_multiplier
          FROM employee e JOIN workload_policy wp
            ON wp.employment_type = e.employment_type
         WHERE e.employee_id = ?
    """, (employee_id,))
    return dict(fallback) if fallback else None


# ---------------------------------------------------------------------------
# 事件解析（LLM 优先，规则兜底）
# ---------------------------------------------------------------------------
_WEEKDAY_CHARS = "一二三四五六日"


def _infer_template(text: str) -> str | None:
    if any(k in text for k in ("中午", "午间", "午餐")):
        return "MIDDAY"
    if any(k in text for k in ("晚班", "晚高峰", "晚上", "傍晚")):
        return "EVENING"
    if any(k in text for k in ("闭店", "打烊")):
        return "CLOSE"
    if any(k in text for k in ("早班", "早上", "早高峰", "上午", "明早")):
        return "MORNING"
    return None


def _leave_business_date(text: str) -> str:
    """解析目标排班日期；明确写出的周几/日期优先于“明天/明早”。"""
    text = text or ""
    week_start = datetime.strptime(config.DEMO_WEEK_START, "%Y-%m-%d").date()
    week_dates = {(week_start + timedelta(days=i)).isoformat() for i in range(7)}

    match = re.search(r"(20\d{2}-\d{2}-\d{2})", text)
    if match and match.group(1) in week_dates:
        return match.group(1)

    match = re.search(r"(\d{1,2})月(\d{1,2})[日号]?", text)
    if match:
        candidate = f"{week_start.year:04d}-{int(match.group(1)):02d}-{int(match.group(2)):02d}"
        if candidate in week_dates:
            return candidate

    weekdays = {
        "日" if day == "天" else day
        for day in re.findall(r"(?:周|星期|礼拜)([一二三四五六日天])", text)
    }
    if len(weekdays) > 1:
        raise AgentError("消息中有多个星期日期，请确认要调整哪一天的排班。")
    if weekdays:
        offset = _WEEKDAY_CHARS.index(weekdays.pop())
        return (week_start + timedelta(days=offset)).isoformat()

    event_date = datetime.strptime(
        config.utc_to_local_date(config.DEMO_EVENT_TIME), "%Y-%m-%d"
    ).date()
    for keyword, offset in (("后天", 2), ("明天", 1), ("明日", 1), ("明早", 1),
                            ("今天", 0), ("今日", 0), ("今晚", 0)):
        if keyword in text:
            candidate = (event_date + timedelta(days=offset)).isoformat()
            if candidate in week_dates:
                return candidate
    return config.DEMO_BUSINESS_DATE


def _fallback_parse(text: str, context: dict[str, Any], hint: str | None) -> dict[str, Any]:
    text = text or ""
    employees = context["employees"]
    employee_id = hint
    if not employee_id:
        for emp in employees:
            if emp["employee_id"] in text or emp["name"] in text:
                employee_id = emp["employee_id"]
                break
    if not employee_id:
        # 演示场景默认给一个符合“明早有课”的员工
        employee_id = "EMP002"
    template = _infer_template(text) or "MORNING"
    shift = next(
        (s for s in context["shifts"] if s["template_code"] == template),
        context["shifts"][0],
    )
    leave_type = "SICK" if any(k in text for k in ("病", "不舒服", "不太舒服")) else "PERSONAL"
    confidence = 0.55 if hint else 0.45
    return {
        "employee_id": employee_id,
        "business_date": context["business_date"],
        "template_code": shift["template_code"],
        "start_local": shift["start_local"],
        "end_local": shift["end_local"],
        "leave_type": leave_type,
        "reason": text.strip() or "临时请假",
        "confidence": confidence,
    }


def _normalize_parse(data: dict[str, Any], context: dict[str, Any],
                     hint: str | None, text: str = "") -> dict[str, Any]:
    employees = {e["employee_id"]: e for e in context["employees"]}
    employee_id = hint or data.get("employee_id")
    if employee_id not in employees:
        employee_id = hint if hint in employees else None
    if not employee_id:
        raise AgentError("没有识别出请假员工，请在消息中写明员工编号/姓名")
    # 目标日期已在入口按消息中的明确周几/日期解析，LLM 只能选当天的班次
    business_date = context["business_date"]
    # 消息关键词优先，其次 LLM；当天缺少该班次时再用 LLM 结果兜底
    template = _infer_template(text) or data.get("template_code") or "MORNING"
    shift = next((s for s in context["shifts"] if s["template_code"] == template), None)
    if not shift:
        alt = data.get("template_code")
        if alt and alt != template:
            template = alt
            shift = next((s for s in context["shifts"] if s["template_code"] == template), None)
    if not shift:
        raise AgentError(f"没有找到 {business_date} 的 {template} 班次")

    def _hhmm(value: Any, fallback: str) -> str:
        try:
            return datetime.strptime(str(value), "%H:%M").strftime("%H:%M")
        except (TypeError, ValueError):
            return fallback

    start_local = _hhmm(data.get("start_local"), shift["start_local"])
    end_local = _hhmm(data.get("end_local"), shift["end_local"])
    clock = r"(?<!\d)([01]?\d|2[0-3])\s*(?:[:：]([0-5]\d)|点\s*(半|[0-5]?\d分)?)\s*(?:左右|多)?\s*"
    departure = re.search(clock + r"(?:想|要|得|就|提前|先|需要|准备){0,3}(?:离开|走|下班)", text)
    arrival = re.search(
        clock + r"(?:才|才能|能|会|再|可以|左右)*\s*"
        r"(?:到(?:岗|店|公司|门店)|来上班|上班|打卡|[到来](?!\w))",
        text,
    )
    if arrival and departure:
        raise AgentError("消息中同时有到岗和离岗时间，请确认要请假的起止时间。")
    if arrival or departure:
        hour, digits, minute = (arrival or departure).groups()
        minutes = int(digits or (30 if minute == "半" else (minute or "0").rstrip("分")))
        time_local = f"{int(hour):02d}:{minutes:02d}"
        if arrival:
            start_local, end_local = shift["start_local"], time_local
        else:
            start_local, end_local = time_local, shift["end_local"]
    elif re.search("早点走|早退|提前(?:走|离开|下班)", text):
        raise AgentError("请确认几点离开，例如 10:00 离开。")
    elif re.search("迟到|晚点(?:到|来|上班)", text):
        raise AgentError("请确认几点到岗，例如 09:00 到岗。")
    if not (shift["start_local"] <= start_local < end_local <= shift["end_local"]):
        raise AgentError("请假时段超出所选班次，请确认班次和请假时间。")
    leave_type = str(data.get("leave_type") or "PERSONAL").upper()
    if leave_type not in {"SICK", "PERSONAL", "EMERGENCY", "ANNUAL", "OTHER"}:
        leave_type = "PERSONAL"
    return {
        "employee_id": employee_id,
        "employee_name": employees[employee_id]["name"],
        "business_date": business_date,
        "template_code": shift["template_code"],
        "shift_name": shift.get("name") or shift["template_code"],
        "shift": shift,
        "start_local": start_local,
        "end_local": end_local,
        "leave_type": leave_type,
        "reason": str(data.get("reason") or "临时请假")[:200],
        "confidence": float(data.get("confidence") or 0.5),
    }


def _detect_gaps(db, case_id: int, shift_id: int, start_at: str | None = None,
                 end_at: str | None = None) -> list[dict[str, Any]]:
    rows = db.execute("""
        SELECT requirement_id, role_label, MAX(gap_count) AS gap_count,
               MIN(MAX(segment_start, COALESCE(:start, segment_start))) AS shift_start_at,
               MAX(MIN(segment_end, COALESCE(:end, segment_end))) AS shift_end_at,
               SUM(gap_count * CAST(ROUND((
                   julianday(MIN(segment_end, COALESCE(:end, segment_end))) -
                   julianday(MAX(segment_start, COALESCE(:start, segment_start)))
               ) * 1440) AS INTEGER)) AS gap_minutes
          FROM v_requirement_coverage_segments
         WHERE shift_id = :shift AND gap_count > 0
           AND segment_start < COALESCE(:end, segment_end)
           AND segment_end > COALESCE(:start, segment_start)
         GROUP BY requirement_id, role_label
         ORDER BY requirement_id
    """, {"shift": shift_id, "start": start_at, "end": end_at}).fetchall()
    gaps = []
    for seq, row in enumerate(rows, start=1):
        start = row["shift_start_at"]
        end = row["shift_end_at"]
        duration = int(round((
            datetime.strptime(end, "%Y-%m-%dT%H:%M:%SZ")
            - datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ")
        ).total_seconds() / 60))
        gap_id = db.execute("""
            INSERT INTO coverage_gap
                (case_id, shift_id, requirement_id, seq, gap_count, gap_minutes,
                 window_start_at, window_end_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'SEARCHING')
        """, (case_id, shift_id, row["requirement_id"], seq, row["gap_count"],
              row["gap_minutes"], start, end)).lastrowid
        gaps.append({"gap_id": gap_id, "requirement_id": row["requirement_id"],
                     "role_label": row["role_label"], "gap_count": row["gap_count"],
                     "gap_minutes": row["gap_minutes"],
                     "window_minutes": duration,
                     "window_start_at": start, "window_end_at": end})
    return gaps


def _persist_options(db, gap: dict[str, Any], weights: dict[str, float]) -> list[dict[str, Any]]:
    eligible, blocked = rules.evaluate_gap(db, gap["gap_id"], weights)
    removed_cost = 0
    if eligible and gap["gap_count"] == 1:
        old = one(db, """
            SELECT a.employee_id, a.planned_minutes,
                   a.planned_start_at, a.planned_end_at, l.start_at, l.end_at
              FROM coverage_gap g
              JOIN replacement_case c ON c.case_id = g.case_id
              JOIN leave_request l ON l.leave_id = c.leave_id
              JOIN assignment a ON a.shift_id = g.shift_id AND a.employee_id = l.employee_id
             WHERE g.gap_id = ? AND a.status IN ('PLANNED', 'CONFIRMED')
               AND a.planned_start_at < l.end_at AND a.planned_end_at > l.start_at
             LIMIT 1
        """, (gap["gap_id"],))
        if old and (load := _weekly_load(db, old["employee_id"])):
            removed_minutes = min(old["planned_minutes"],
                                  _minutes_between(max(old["planned_start_at"], old["start_at"]),
                                                   min(old["planned_end_at"], old["end_at"])))
            removed_cost = rules.marginal_cost_from(
                load["hourly_rate_cents"], load["assigned_minutes"], -removed_minutes,
                load["weekly_regular_minutes"], load["overtime_multiplier"],
            )
    rows: list[dict[str, Any]] = []
    for rank, cand in enumerate(eligible, start=1):
        if solver := cand["score_detail"].get("solver"):
            solver["net_cost_delta_cents"] = removed_cost + cand["cost_estimate_cents"]
        reason = (f"技能/雇佣类型匹配；可用时间覆盖 {cand['local_start']}-{cand['local_end']}；"
                  f"周余量 {cand['weekly_cap_minutes'] - cand['weekly_minutes'] - cand['window_minutes']}min；"
                  f"边际成本 {cand['cost_estimate_cents'] / 100:.2f} 元")
        option_id = db.execute("""
            INSERT INTO candidate_option
                (gap_id, employee_id, rank_no, total_score, score_detail_json,
                 eligibility, coverage_start_at, coverage_end_at, coverage_minutes,
                 cost_estimate_cents, status, reason_text, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'ELIGIBLE', ?, ?, ?, ?, 'RANKED', ?, ?, ?)
        """, (gap["gap_id"], cand["employee_id"], rank, cand["total_score"],
              json_text(cand["score_detail"]), gap["window_start_at"], gap["window_end_at"],
              gap["window_minutes"], cand["cost_estimate_cents"], reason, _now(), _now())).lastrowid
        db.execute("""
            INSERT INTO rule_evaluation
                (rule_code, subject_type, subject_id, result, detail_text, snapshot_json, evaluated_at)
            VALUES ('R-LABOR-WEEKLY-CAP', 'CANDIDATE', ?, 'PASS', '预计周工时未超上限', ?, ?)
        """, (str(option_id), json_text({
            "week_minutes_before": cand["weekly_minutes"],
            "add_minutes": cand["window_minutes"],
            "week_minutes_after": cand["weekly_minutes"] + cand["window_minutes"],
            "cap_minutes": cand["weekly_cap_minutes"],
        }), _now()))
        rows.append({**cand, "option_id": option_id, "gap_id": gap["gap_id"], "rank_no": rank})

    offset = len(eligible) + 1
    for cand in blocked:
        snapshot = {
            "rule": cand["blocked_rule_code"],
            "reason": cand["reason"],
            "week_minutes_before": cand["weekly_minutes"],
            "add_minutes": cand["window_minutes"],
            "week_minutes_after": cand["weekly_minutes"] + cand["window_minutes"],
            "cap_minutes": cand["weekly_cap_minutes"],
        }
        option_id = db.execute("""
            INSERT INTO candidate_option
                (gap_id, employee_id, rank_no, total_score, score_detail_json,
                 eligibility, blocked_rule_code, block_reason,
                 coverage_start_at, coverage_end_at, coverage_minutes,
                 cost_estimate_cents, status, reason_text, created_at, updated_at)
            VALUES (?, ?, ?, 0.0, ?, 'BLOCKED', ?, ?, ?, ?, ?, ?, 'RANKED', ?, ?, ?)
        """, (gap["gap_id"], cand["employee_id"], offset,
              json_text({"hard_blocked": True, "rule": cand["blocked_rule_code"],
                         "reason": cand["reason"]}),
              cand["blocked_rule_code"], cand["reason"],
              gap["window_start_at"], gap["window_end_at"], gap["window_minutes"],
              rules.marginal_cost_cents(cand), "排序后未通过硬约束，不进入联系队列。",
              _now(), _now())).lastrowid
        db.execute("""
            INSERT INTO rule_evaluation
                (rule_code, subject_type, subject_id, result, detail_text, snapshot_json, evaluated_at)
            VALUES (?, 'CANDIDATE', ?, 'FAIL', ?, ?, ?)
        """, (cand["blocked_rule_code"], str(option_id), cand["reason"],
              json_text(snapshot), _now()))
        rows.append({**cand, "option_id": option_id, "gap_id": gap["gap_id"], "rank_no": offset,
                     "total_score": 0})
        offset += 1
    return rows


# ---------------------------------------------------------------------------
# 协商 / 变更
# ---------------------------------------------------------------------------
def _notify(db, case_id: int, gap_id: int, option_id: int, employee_id: str,
            start_at: str, end_at: str, role_label: str = "伙伴") -> int:
    start_local = config.utc_to_local(start_at)
    end_local = config.utc_to_local(end_at)
    text = (f"店长：{start_local}-{end_local} 的{role_label}岗位缺人，"
            f"能来顶班吗？回复“同意”或“拒绝+原因”。")
    negotiation_id = db.execute("""
        INSERT INTO negotiation
            (option_id, round_no, channel, status, request_text, sent_at, expires_at)
        VALUES (?, (SELECT COALESCE(MAX(round_no), 0) + 1 FROM negotiation WHERE option_id = ?),
                'SIMULATED', 'SENT', ?, ?, ?)
    """, (option_id, option_id, text, _now(), _add_minutes(_now(), 10))).lastrowid
    db.execute("UPDATE candidate_option SET status = 'NOTIFIED', updated_at = ? WHERE option_id = ?",
               (_now(), option_id))
    db.execute("UPDATE coverage_gap SET status = 'NEGOTIATING' WHERE gap_id = ?", (gap_id,))
    db.execute("UPDATE replacement_case SET status = 'NEGOTIATING' WHERE case_id = ?", (case_id,))
    return negotiation_id


def _next_eligible_option(db, gap_id: int, after_rank: int) -> dict[str, Any] | None:
    row = one(db, """
        SELECT * FROM candidate_option
         WHERE gap_id = ? AND eligibility = 'ELIGIBLE' AND status = 'RANKED'
           AND rank_no > ?
         ORDER BY rank_no LIMIT 1
    """, (gap_id, after_rank))
    return dict(row) if row else None


def _relay_options(db, case: dict[str, Any]) -> list[dict]:
    plans = (case.get("ranking_profile") or {}).get("relay", {}).get("plans", [])
    if not plans:
        raise AgentError("接力方案不存在，请重新评估")
    options = []
    for segment in plans[0]["segments"]:
        option = one(db, """
            SELECT o.*, e.name FROM candidate_option o JOIN employee e USING (employee_id)
             WHERE o.option_id = ?
        """, (segment["option_id"],))
        if not option:
            raise AgentError("接力候补不存在，请重新评估")
        options.append(dict(option))
    return options


def _offer_relay(db, case_id: int, gap: dict) -> dict | None:
    approved = [dict(row) for row in db.execute("""
        SELECT * FROM candidate_option WHERE gap_id = ? AND status = 'ACCEPTED'
    """, (gap["gap_id"],))]
    declined = {row["employee_id"] for row in db.execute("""
        SELECT employee_id FROM candidate_option WHERE gap_id = ? AND status = 'DECLINED'
    """, (gap["gap_id"],))}
    shift = one(db, """
        SELECT s.shift_id, s.break_minutes FROM shift s JOIN coverage_gap g USING (shift_id) WHERE g.gap_id = ?
    """, (gap["gap_id"],))
    if not shift or shift["break_minutes"]:
        return None
    declined.update(row["employee_id"] for row in rules.candidate_rows(db, gap["gap_id"])
                    if _reserved_elsewhere(db, row["employee_id"], shift["shift_id"], case_id))
    planned = relay.prepare(db, gap, declined, approved)
    planned["minimum_hours"] = config.MIN_REPLACEMENT_HOURS
    planned["slot_minutes"] = config.PLANNING_SLOT_MINUTES
    db.execute("""
        UPDATE candidate_option SET status = 'WITHDRAWN', updated_at = ?
         WHERE gap_id = ? AND status = 'RANKED' AND json_extract(score_detail_json, '$.relay') = 1
    """, (_now(), gap["gap_id"]))
    for segment in planned["plans"][0]["segments"] if planned["plans"] else ():
        name = segment["employee_id"]
        accepted = next((row for row in approved if row["employee_id"] == name), None)
        if accepted:
            segment["option_id"] = accepted["option_id"]
            continue
        detail = {"relay": True, "solver": {"method": "cp_sat", "status": planned["plans"][0]["status"]}}
        row = one(db, """
            INSERT INTO candidate_option
                (gap_id, employee_id, rank_no, total_score, score_detail_json,
                 eligibility, coverage_start_at, coverage_end_at, coverage_minutes,
                 cost_estimate_cents, status, reason_text)
            VALUES (?, ?, (SELECT COALESCE(MAX(rank_no), 0) + 1 FROM candidate_option WHERE gap_id = ?),
                    0, ?, 'ELIGIBLE', ?, ?, ?, ?, 'RANKED', '分时接力，覆盖区间内逐小时合规')
            ON CONFLICT(gap_id, employee_id) DO UPDATE SET
                score_detail_json = excluded.score_detail_json, eligibility = 'ELIGIBLE',
                blocked_rule_code = NULL, block_reason = NULL, coverage_start_at = excluded.coverage_start_at,
                coverage_end_at = excluded.coverage_end_at, coverage_minutes = excluded.coverage_minutes,
                cost_estimate_cents = excluded.cost_estimate_cents, status = 'RANKED',
                reason_text = excluded.reason_text, updated_at = ?
            RETURNING option_id
        """, (gap["gap_id"], name, gap["gap_id"], json_text(detail), segment["start_at"],
              segment["end_at"], segment["minutes"], segment["cost_cents"], _now()))
        segment["option_id"] = row["option_id"]
    db.execute("""
        UPDATE replacement_case SET ranking_profile_json = json_set(COALESCE(ranking_profile_json, '{}'),
                                                                    '$.relay', json(?))
         WHERE case_id = ?
    """, (json_text(planned), case_id))
    if not planned["plans"]:
        db.execute("""
            UPDATE candidate_option SET status = 'WITHDRAWN', updated_at = ?
             WHERE gap_id = ? AND status = 'ACCEPTED'
        """, (_now(), gap["gap_id"]))
        return None
    db.execute("""
        UPDATE replacement_case SET strategy = 'SPLIT_RELAY', summary = '接力方案等待成员确认'
         WHERE case_id = ?
    """, (case_id,))
    option = next((item for item in _relay_options(db, {
        "ranking_profile": {"relay": planned},
    }) if item["status"] == "RANKED"), None)
    if option is None:
        raise AgentError("接力方案缺少待确认候补")
    return _notify_option(db, case_id, gap, option)


def _notify_option(db, case_id: int, gap: dict, option: dict) -> dict:
    requirement = one(db, "SELECT role_label FROM shift_requirement WHERE requirement_id = ?",
                      (gap["requirement_id"],))
    negotiation_id = _notify(db, case_id, gap["gap_id"], option["option_id"], option["employee_id"],
                             option["coverage_start_at"], option["coverage_end_at"],
                             requirement["role_label"] if requirement else "伙伴")
    return {
        "gap_id": gap["gap_id"], "option_id": option["option_id"], "employee_id": option["employee_id"],
        "negotiation_id": negotiation_id, "rank_no": option["rank_no"],
    }


# ---------------------------------------------------------------------------
# 并发事件协调：一个候选人只能占一个岗位，多个请假事件之间需要自动让位
# ---------------------------------------------------------------------------
def _coverage_for_gap(db, gap_id: int) -> dict[str, Any] | None:
    row = one(db, """
        SELECT MIN(c.covered_count) AS covered_count, MAX(c.min_count) AS min_count,
               MAX(c.gap_count) AS gap_count
          FROM coverage_gap g
          JOIN v_requirement_coverage_segments c
            ON c.requirement_id = g.requirement_id AND c.shift_id = g.shift_id
           AND c.segment_start < g.window_end_at AND c.segment_end > g.window_start_at
         WHERE g.gap_id = ?
         GROUP BY g.gap_id
    """, (gap_id,))
    return dict(row) if row else None


def _candidate_state(db, gap_id: int, employee_id: str) -> tuple[str, str | None, str]:
    rows = rules.candidate_rows(db, gap_id)
    row = next((r for r in rows if r["employee_id"] == employee_id), None)
    if not row:
        return "BLOCKED", "R-ASSIGN-CONFLICT", "候选已不在可排班池（离职/调店/不符合条件）"
    return rules.judge_candidate(row)


def _reserving_case(db, employee_id: str, shift_id: int, case_id: int) -> int | None:
    row = one(db, """
        SELECT g.case_id
          FROM negotiation n
          JOIN candidate_option o ON o.option_id = n.option_id
          JOIN coverage_gap g ON g.gap_id = o.gap_id
          JOIN shift s ON s.shift_id = g.shift_id
          JOIN shift target ON target.shift_id = ?
         WHERE n.status = 'SENT'
           AND o.employee_id = ?
           AND g.case_id <> ?
           AND s.start_at < target.end_at
           AND s.end_at > target.start_at
         ORDER BY g.case_id
         LIMIT 1
    """, (shift_id, employee_id, case_id))
    return row["case_id"] if row else None


def _reserved_elsewhere(db, employee_id: str, shift_id: int, case_id: int) -> bool:
    """候选是否已被同一时段的其他案件通知中（防止两个事件同时锁定同一人）。"""
    return _reserving_case(db, employee_id, shift_id, case_id) is not None


def _pending_for_case(db, case_id: int) -> dict[str, Any] | None:
    row = one(db, """
        SELECT n.negotiation_id, n.option_id, o.employee_id, o.gap_id, o.rank_no,
               e.name AS employee_name
          FROM negotiation n
          JOIN candidate_option o ON o.option_id = n.option_id
          JOIN employee e ON e.employee_id = o.employee_id
         WHERE n.status = 'SENT'
           AND o.gap_id IN (SELECT gap_id FROM coverage_gap WHERE case_id = ?)
         ORDER BY n.negotiation_id DESC LIMIT 1
    """, (case_id,))
    return dict(row) if row else None


def _cancel_pending(db, negotiation_id: int, option_id: int, reason: str) -> None:
    db.execute("""
        UPDATE negotiation SET status = 'CANCELLED', reply_text = ?, replied_at = ?
         WHERE negotiation_id = ? AND status = 'SENT'
    """, (reason, _now(), negotiation_id))
    db.execute("""
        UPDATE candidate_option
           SET status = 'WITHDRAWN',
               reason_text = COALESCE(reason_text, '') || '；' || ?,
               updated_at = ?
         WHERE option_id = ?
    """, (reason, _now(), option_id))


def _mark_option_withdrawn(db, option_id: int, reason: str) -> None:
    db.execute("""
        UPDATE candidate_option
           SET status = 'WITHDRAWN',
               reason_text = COALESCE(reason_text, '') || '；' || ?,
               updated_at = ?
         WHERE option_id = ? AND status IN ('RANKED', 'NOTIFIED')
    """, (reason, _now(), option_id))


def _notify_next_for_case(db, case_id: int) -> bool:
    """为案件找一个“当前真实可用且未被其他案件占用”的候选并通知。"""
    case = one(db, "SELECT * FROM replacement_case WHERE case_id = ?", (case_id,))
    if not case:
        return False
    pending = _pending_for_case(db, case_id)
    if pending:
        return True
    gaps = db.execute("""
        SELECT g.*, r.role_label, s.start_at AS shift_start_at, s.end_at AS shift_end_at
          FROM coverage_gap g
          JOIN shift_requirement r ON r.requirement_id = g.requirement_id
          JOIN shift s ON s.shift_id = g.shift_id
         WHERE g.case_id = ?
         ORDER BY g.seq
    """, (case_id,)).fetchall()
    joint_single = json.loads(case["ranking_profile_json"] or "{}").get("joint_single", False)
    for gap in gaps:
        if gap["status"] == "FILLED":
            continue
        cov = _coverage_for_gap(db, gap["gap_id"])
        if cov and cov["gap_count"] == 0:
            continue
        options = db.execute("""
            SELECT o.*, e.name
              FROM candidate_option o
              JOIN employee e ON e.employee_id = o.employee_id
             WHERE o.gap_id = ? AND o.eligibility = 'ELIGIBLE' AND o.status = 'RANKED'
             ORDER BY o.rank_no
        """, (gap["gap_id"],)).fetchall()
        for option in options:
            if joint_single and one(db, """
                SELECT 1 FROM candidate_option o JOIN coverage_gap g USING (gap_id)
                 WHERE g.case_id = ? AND o.employee_id = ? AND o.status = 'DECLINED'
            """, (case_id, option["employee_id"])):
                continue
            if joint_single and any(
                _candidate_state(db, other["gap_id"], option["employee_id"])[0] != "ELIGIBLE"
                for other in gaps if other["status"] != "FILLED"
            ):
                continue
            reserving_case = _reserving_case(db, option["employee_id"], gap["shift_id"], case_id)
            if reserving_case is not None:
                if reserving_case > case_id:
                    # 更晚创建的案件占用了同一候选：按“先到先处理”原则让位给当前更早案件
                    other_pending = _pending_for_case(db, reserving_case)
                    if other_pending and other_pending["employee_id"] == option["employee_id"]:
                        _cancel_pending(db, other_pending["negotiation_id"],
                                        other_pending["option_id"],
                                        "候选人已优先分配给更早的请假事件")
                        _audit(db, case["correlation_id"], "candidate.priority_preempt",
                               "CANDIDATE_OPTION", other_pending["option_id"], None,
                               {"employee_id": option["employee_id"],
                                "from_case": reserving_case, "to_case": case_id})
                    else:
                        continue
                else:
                    continue
            eligibility, rule_code, reason = _candidate_state(db, gap["gap_id"], option["employee_id"])
            if eligibility != "ELIGIBLE":
                _mark_option_withdrawn(db, option["option_id"],
                                       f"状态已变化，不再满足硬约束：{reason}")
                continue
            _notify(db, case_id, gap["gap_id"], option["option_id"], option["employee_id"],
                    gap["window_start_at"], gap["window_end_at"], gap["role_label"])
            _audit(db, case["correlation_id"], "candidate.notify", "CANDIDATE_OPTION",
                   option["option_id"], None,
                   {"employee_id": option["employee_id"], "reason": "通知当前有效候选"})
            return True
    return False


def _reconcile_case(db, case_id: int) -> None:
    """重算一个案件的真实覆盖/待回复状态；处理被其他事件先占用的候选。"""
    case = one(db, "SELECT * FROM replacement_case WHERE case_id = ?", (case_id,))
    if not case or case["status"] in {"RESOLVED", "CLOSED", "ESCALATED"}:
        return
    gaps = db.execute("""
        SELECT g.*, r.role_label
          FROM coverage_gap g
          JOIN shift_requirement r ON r.requirement_id = g.requirement_id
         WHERE g.case_id = ?
         ORDER BY g.seq
    """, (case_id,)).fetchall()

    # 1) 其他事件补位后，本案件缺口可能已经达标；同时用全局覆盖刷新剩余缺口口径
    for gap in gaps:
        if gap["status"] == "FILLED":
            continue
        cov = _coverage_for_gap(db, gap["gap_id"])
        if not cov:
            continue
        if cov["gap_count"] == 0:
            window = _minutes_between(gap["window_start_at"], gap["window_end_at"])
            db.execute("""
                UPDATE coverage_gap
                   SET status = 'FILLED', covered_minutes = gap_minutes, resolved_at = ?
                 WHERE gap_id = ?
            """, (_now(), gap["gap_id"]))
            db.execute("""
                INSERT INTO rule_evaluation
                    (rule_code, subject_type, subject_id, result, detail_text, snapshot_json, evaluated_at)
                VALUES ('R-STAFF-PEAK-BARISTA', 'GAP', ?, 'PASS',
                        '缺口已由其他补位事件覆盖', ?, ?)
            """, (str(gap["gap_id"]), json_text({"window_minutes": window}), _now()))
            _audit(db, case["correlation_id"], "gap.filled_by_other_case", "COVERAGE_GAP",
                   gap["gap_id"], None, {"covered_count": cov["covered_count"]})
        else:
            # 同一时段其他请假/补位会改变剩余缺口人数，刷新显示口径（缺口人时按剩余人数重算）
            window = _minutes_between(gap["window_start_at"], gap["window_end_at"])
            db.execute("""
                UPDATE coverage_gap
                   SET gap_count = ?, gap_minutes = ?, covered_minutes = 0,
                       status = 'NEGOTIATING'
                 WHERE gap_id = ? AND status != 'ESCALATED'
            """, (cov["gap_count"], cov["gap_count"] * window, gap["gap_id"]))

    # 2) 取消已填缺口上的待回复通知
    pending = _pending_for_case(db, case_id)
    if pending:
        cov = _coverage_for_gap(db, pending["gap_id"])
        if cov and cov["gap_count"] == 0:
            _cancel_pending(db, pending["negotiation_id"], pending["option_id"],
                            "该缺口已由其他补位覆盖")
            pending = None
        else:
            eligibility, _rule, reason = _candidate_state(db, pending["gap_id"],
                                                          pending["employee_id"])
            shift_id = one(db, "SELECT shift_id FROM coverage_gap WHERE gap_id = ?",
                           (pending["gap_id"],))["shift_id"]
            if eligibility != "ELIGIBLE" or _reserved_elsewhere(db, pending["employee_id"],
                                                                shift_id, case_id):
                _cancel_pending(db, pending["negotiation_id"], pending["option_id"],
                                f"候选状态已变化：{reason}")
                pending = None

    # 3) 没有有效待回复，则通知下一个候选
    if pending is None:
        _notify_next_for_case(db, case_id)

    # 3.1) 清理已经不再满足硬约束的 RANKED 选项（例如已被其他事件排进同一班次）
    for gap in db.execute("""
        SELECT gap_id, status FROM coverage_gap WHERE case_id = ? ORDER BY seq
    """, (case_id,)).fetchall():
        if gap["status"] == "FILLED":
            continue
        for option in db.execute("""
            SELECT option_id, employee_id FROM candidate_option
             WHERE gap_id = ? AND eligibility = 'ELIGIBLE' AND status = 'RANKED'
        """, (gap["gap_id"],)).fetchall():
            eligibility, _rule, reason = _candidate_state(db, gap["gap_id"], option["employee_id"])
            if eligibility != "ELIGIBLE":
                _mark_option_withdrawn(db, option["option_id"],
                                       f"状态已变化：{reason}")

    # 4) 重算案件状态
    gaps = db.execute("""
        SELECT * FROM coverage_gap WHERE case_id = ? ORDER BY seq
    """, (case_id,)).fetchall()
    open_gaps = [g for g in gaps if g["status"] != "FILLED"]
    filled_any = any(g["status"] == "FILLED" for g in gaps)
    run_id = _run_id_for_case(db, case_id)
    if not open_gaps:
        db.execute("""
            UPDATE replacement_case SET status = 'RESOLVED', closed_at = ?, summary = ?
             WHERE case_id = ?
        """, (_now(), "所有缺口已补齐，案件关闭", case_id))
        db.execute("UPDATE change_event SET status = 'COMPLETED', processed_at = ? WHERE event_id = ?",
                   (_now(), case["event_id"]))
        if run_id:
            _step(db, run_id, "DECISION", "reconcile_case",
                  {"case_id": case_id}, {"status": "RESOLVED"})
            _finish_run(db, run_id, "SUCCEEDED", "所有缺口已补齐")
        _audit(db, case["correlation_id"], "case.resolved", "REPLACEMENT_CASE",
               case_id, None, {"reason": "all_gaps_filled"})
    else:
        pending = _pending_for_case(db, case_id)
        if not pending and len(open_gaps) == 1 and open_gaps[0]["gap_count"] == 1:
            pending = _offer_relay(db, case_id, open_gaps[0])
        if not pending:
            # 没有任何可通知候选：升级审批
            payload = [{"gap_id": g["gap_id"], "role_label": "岗位",
                        "gap_count": g["gap_count"],
                        "window_minutes": _minutes_between(g["window_start_at"], g["window_end_at"])}
                       for g in open_gaps]
            _escalate_case(db, dict(case), payload,
                           "当前无可用候选，转店长审批", severity="CRITICAL")
            if run_id:
                _step(db, run_id, "DECISION", "escalate", {"reason": "no_available_candidate"},
                      {"status": "NEED_APPROVAL"})
                _finish_run(db, run_id, "NEED_APPROVAL", "无可用候选，已升级审批")
        else:
            db.execute("UPDATE replacement_case SET status = ? WHERE case_id = ?",
                       ("PARTIALLY_FILLED" if filled_any else "NEGOTIATING", case_id))
            db.execute("UPDATE change_event SET status = 'PROCESSING' WHERE event_id = ?",
                       (case["event_id"],))
            if run_id:
                _finish_run(db, run_id, "RUNNING",
                            f"等待 {pending['employee_name']} 回复" if pending else "等待候选回复")


def _reconcile_shift_cases(db, shift_id: int) -> None:
    rows = db.execute("""
        SELECT DISTINCT g.case_id FROM coverage_gap g JOIN replacement_case c USING (case_id)
         WHERE g.shift_id = ? AND COALESCE(c.strategy, '') <> 'SPLIT_RELAY'
    """, (shift_id,)).fetchall()
    for row in sorted((r["case_id"] for r in rows)):
        _reconcile_case(db, row)


def _apply_replacement(db, case: dict[str, Any], gap: dict[str, Any],
                       options: list[dict[str, Any]]) -> int:
    """替换排班 + 变更单（调用方已开启事务）。"""
    shift = one(db, "SELECT * FROM shift WHERE shift_id = ?", (gap["shift_id"],))
    if not shift:
        raise AgentError("目标班次不存在")
    leave = one(db, "SELECT * FROM leave_request WHERE leave_id = ?", (case["leave_id"],))
    if not leave:
        raise AgentError("未找到请假记录")
    leave_employee = one(db, "SELECT * FROM employee WHERE employee_id = ?",
                         (leave["employee_id"],))
    split = case["strategy"] == "SPLIT_RELAY"
    period_id = shift["period_id"]
    cost_before = _schedule_cost(db, period_id)
    if (not options or options[0]["coverage_start_at"] != gap["window_start_at"]
            or options[-1]["coverage_end_at"] != gap["window_end_at"]
            or any(left["coverage_end_at"] != right["coverage_start_at"]
                   for left, right in zip(options, options[1:]))):
        raise AgentError("补位时段不连续或未覆盖全部缺口")

    old = one(db, """
        SELECT * FROM assignment
         WHERE shift_id = ? AND employee_id = ? AND status IN ('PLANNED','CONFIRMED')
         LIMIT 1
    """, (gap["shift_id"], leave["employee_id"]))
    employee_ids = {item["employee_id"] for item in options} | {leave["employee_id"]}
    employee_costs = {name: _employee_period_cost(db, period_id, name) for name in employee_ids}
    retained = None
    if old:
        start, end = old["planned_start_at"], old["planned_end_at"]
        before = start < leave["start_at"]
        after = leave["end_at"] < end
        if before or after:
            if (before and after) or old["break_minutes"]:
                raise AgentError("此请假需人工拆分原班次或核对休息时段")
            start, end = (start, leave["start_at"]) if before else (leave["end_at"], end)
            retained = {"planned_start_at": start, "planned_end_at": end,
                        "planned_minutes": _minutes_between(start, end)}
            db.execute("""UPDATE assignment SET planned_start_at = ?, planned_end_at = ?,
                             planned_minutes = ?, updated_at = ? WHERE assignment_id = ?""",
                       (start, end, retained["planned_minutes"], _now(), old["assignment_id"]))
        else:
            db.execute("UPDATE assignment SET status = 'REPLACED', updated_at = ? WHERE assignment_id = ?",
                       (_now(), old["assignment_id"]))

    added = []
    for option in options:
        employee = one(db, "SELECT * FROM employee WHERE employee_id = ?", (option["employee_id"],))
        start, end = option["coverage_start_at"], option["coverage_end_at"]
        breaks = shift["break_minutes"] if not split and (start, end) == (shift["start_at"], shift["end_at"]) else 0
        minutes = _minutes_between(start, end) - breaks
        if not employee or minutes <= 0:
            raise AgentError("无效的补位员工或时段")
        assignment_id = db.execute("""
            INSERT INTO assignment
                (shift_id, employee_id, planned_start_at, planned_end_at,
                 break_minutes, planned_minutes, hourly_rate_cents_snapshot,
                 employment_type_snapshot, status, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CONFIRMED', ?)
        """, (shift["shift_id"], employee["employee_id"], start, end,
              breaks, minutes, employee["hourly_rate_cents"], employee["employment_type"],
              "SPLIT" if split else "REPLACEMENT")).lastrowid
        added.append((option, assignment_id, minutes, employee["hourly_rate_cents"]))

    cost_after = _schedule_cost(db, period_id)
    cost_delta = cost_after["total_cost_cents"] - cost_before["total_cost_cents"]
    minutes_delta = cost_after["total_minutes"] - cost_before["total_minutes"]

    deltas = {name: _employee_period_cost(db, period_id, name) - before
              for name, before in employee_costs.items()}
    if sum(deltas.values()) != cost_delta:
        raise AgentError("变更明细净成本与变更单不一致")
    if split and one(db, "SELECT 1 FROM v_shift_requirement_coverage WHERE shift_id = ? AND gap_count > 0",
           (gap["shift_id"],)):
        raise AgentError("补位后班次仍有未覆盖时段")

    template = one(db, "SELECT template_name FROM shift_template WHERE store_id = ? AND template_code = ?",
                   (shift["store_id"], shift["template_code"]))
    template_name = template["template_name"] if template else "班次"
    names = "、".join(option["name"] for option in options)
    title = f"周六{template_name}{'接力' if split else '补位'}：{names}替换{leave_employee['name']}"
    participants = [{"employee_id": option["employee_id"], "rank_no": option["rank_no"],
                     "score": option["total_score"], "reason": option["reason_text"],
                     "start_at": option["coverage_start_at"], "end_at": option["coverage_end_at"]}
                    for option in options]
    basis = {
        "rules_checked": ["R-STAFF-QUALIFICATION", "R-ASSIGN-CONFLICT",
                          "R-LABOR-WEEKLY-CAP", "R-LABOR-REST"],
        "ranking_weights": _weights(db),
    }
    if split:
        basis["relay"] = participants
    else:
        basis["candidate"] = participants[0]
    change_id = db.execute("""
        INSERT INTO schedule_change
            (case_id, store_id, change_type, status, business_date, title,
             reason_text, basis_json, cost_before_cents, cost_after_cents,
             cost_delta_cents, minutes_before, minutes_after, minutes_delta,
             created_by)
        VALUES (?, ?, ?, 'DRAFT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'AGENT')
    """, (case["case_id"], case["store_id"], "SPLIT_RELAY" if split else "REPLACE_ASSIGNMENT",
          case["business_date"], title, f"{leave['employee_id']} 已批准请假，由 {names} 补位",
          json_text(basis),
          cost_before["total_cost_cents"], cost_after["total_cost_cents"], cost_delta,
          cost_before["total_minutes"], cost_after["total_minutes"], minutes_delta)).lastrowid

    if old:
        db.execute("""
            INSERT INTO change_item
                (change_id, action, shift_id, employee_id, assignment_id,
                 before_json, after_json, minutes_delta, cost_delta_cents, explanation)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (change_id, "ADJUST" if retained else "REMOVE", gap["shift_id"], leave["employee_id"], old["assignment_id"],
              json_text({"employee_id": leave["employee_id"],
                         "planned_start_at": old["planned_start_at"],
                         "planned_end_at": old["planned_end_at"],
                         "planned_minutes": old["planned_minutes"],
                         "hourly_rate_cents": old["hourly_rate_cents_snapshot"]}),
              json_text(retained) if retained else None,
              (retained["planned_minutes"] if retained else 0) - old["planned_minutes"],
              deltas[leave["employee_id"]], "仅扣除请假时段" if retained else "原排班因已批准请假移除"))
    for option, assignment_id, minutes, rate in added:
        name = option["employee_id"]
        db.execute("""
            INSERT INTO change_item
                (change_id, action, shift_id, employee_id, assignment_id,
                 after_json, minutes_delta, cost_delta_cents, explanation)
            VALUES (?, 'ADD', ?, ?, ?, ?, ?, ?, ?)
        """, (change_id, gap["shift_id"], name, assignment_id,
              json_text({"employee_id": name,
                         "planned_start_at": option["coverage_start_at"],
                         "planned_end_at": option["coverage_end_at"],
                         "planned_minutes": minutes, "hourly_rate_cents": rate}),
              minutes, deltas[name], "接力成员接受" if split else f"候补第 {option['rank_no']} 顺位接受"))
        db.execute("UPDATE assignment SET change_id = ? WHERE assignment_id = ?", (change_id, assignment_id))
        db.execute("UPDATE candidate_option SET status = 'SELECTED', updated_at = ? WHERE option_id = ?",
                   (_now(), option["option_id"]))
        load = _weekly_load(db, name)
        db.execute("""
            INSERT INTO rule_evaluation
                (rule_code, subject_type, subject_id, result, detail_text, snapshot_json, evaluated_at)
            VALUES ('R-LABOR-WEEKLY-CAP', 'ASSIGNMENT', ?, 'PASS',
                    '补位后周工时未超上限', ?, ?)
        """, (str(assignment_id), json_text({"week_minutes_after": load["assigned_minutes"],
                                              "cap_minutes": load["weekly_cap_minutes"]}), _now()))
        _audit(db, case["correlation_id"], "assignment.replace", "ASSIGNMENT", assignment_id,
               {"employee_id": leave["employee_id"]}, {"employee_id": name, "case_id": case["case_id"]})
    db.execute("UPDATE schedule_change SET status = 'APPLIED', applied_at = ? WHERE change_id = ?",
               (_now(), change_id))
    if old:
        db.execute("UPDATE assignment SET change_id = ? WHERE assignment_id = ?",
                   (change_id, old["assignment_id"]))
    # 按本案件缺口自身的人时进度更新（不直接用全局覆盖率，
    # 否则后发生的请假会“反向”把前一个已补上的案件重新判成未完成）
    gap_total = int(gap["gap_minutes"])
    gap_covered = min(gap_total, int(gap["covered_minutes"] or 0) + sum(item[2] for item in added))
    if gap_covered >= gap_total:
        db.execute("""UPDATE coverage_gap
                         SET status = 'FILLED', covered_minutes = gap_minutes,
                             resolved_change_id = ?, resolved_at = ?
                       WHERE gap_id = ?""", (change_id, _now(), gap["gap_id"]))
    else:
        db.execute("""
            UPDATE coverage_gap
               SET status = 'NEGOTIATING', covered_minutes = ?
             WHERE gap_id = ?
        """, (gap_covered, gap["gap_id"]))

    covered = one(db, """
        SELECT covered_count FROM v_shift_requirement_coverage
         WHERE requirement_id = ? AND shift_id = ?
    """, (gap["requirement_id"], gap["shift_id"]))
    requirement = one(db, "SELECT min_count FROM shift_requirement WHERE requirement_id = ?",
                      (gap["requirement_id"],))
    db.execute("""
        INSERT INTO rule_evaluation
            (rule_code, subject_type, subject_id, result, detail_text, snapshot_json, evaluated_at)
        VALUES ('R-STAFF-PEAK-BARISTA', 'SHIFT', ?, 'PASS',
                '补位后各时段岗位人数达标', ?, ?)
    """, (str(gap["shift_id"]), json_text({"covered": covered["covered_count"] if covered else None,
                                            "min_count": requirement["min_count"] if requirement else None}), _now()))
    _audit(db, case["correlation_id"], "change.apply", "SCHEDULE_CHANGE", change_id,
           None, {"cost_delta_cents": cost_delta, "minutes_delta": minutes_delta})
    return change_id


def _escalate_case(db, case: dict[str, Any], gaps: list[dict[str, Any]],
                   reason: str, *, severity: str = "HIGH",
                   plan_type: str = "CROSS_STORE_BORROW",
                   actions: dict[str, Any] | None = None,
                   cost_estimate_cents: int = 0) -> dict[str, Any]:
    shortage = [{"gap_id": g["gap_id"], "role_label": g["role_label"],
                 "missing": g["gap_count"], "window_minutes": g["window_minutes"]} for g in gaps]
    actions = actions or {
        "manual_review": True,
        "note": "由店长协调并确认补位人选。",
        "menu_simplify": ["暂停手冲与特调等复杂饮品", "仅保留美式/拿铁/卡布等标准出品"],
    }
    plan_id = db.execute("""
        INSERT INTO emergency_plan
            (case_id, store_id, plan_type, severity, shortage_json, actions_json,
             expected_impact, risk_text, cost_estimate_cents, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_APPROVAL', ?)
    """, (case["case_id"], case["store_id"], plan_type, severity, json_text(shortage),
          json_text(actions), "在合规前提下尽量满足高峰最低配置",
          reason, cost_estimate_cents, _now())).lastrowid
    approval_id = db.execute("""
        INSERT INTO approval
            (subject_type, subject_id, store_id, requested_by, approver_role, status,
             request_summary, requested_at)
        VALUES ('EMERGENCY_PLAN', ?, ?, 'AGENT', 'STORE_MANAGER', 'PENDING', ?, ?)
    """, (plan_id, case["store_id"], "合规人力无法满足最低配置，申请应急预案审批", _now())).lastrowid
    db.execute("UPDATE emergency_plan SET approval_id = ? WHERE plan_id = ?", (approval_id, plan_id))
    db.execute("UPDATE replacement_case SET status = 'ESCALATED' WHERE case_id = ?", (case["case_id"],))
    db.execute("UPDATE coverage_gap SET status = 'ESCALATED' WHERE case_id = ?", (case["case_id"],))
    if case.get("event_id"):
        db.execute("UPDATE change_event SET status = 'COMPLETED', processed_at = ? WHERE event_id = ?",
                   (_now(), case["event_id"]))
    _audit(db, case["correlation_id"], "escalate", "EMERGENCY_PLAN", plan_id, None,
           {"reason": reason, "approval_id": approval_id})
    return {"plan_id": plan_id, "approval_id": approval_id}


# ---------------------------------------------------------------------------
# 对外动作
# ---------------------------------------------------------------------------
def start_leave_event(text: str, employee_hint: str | None = None) -> dict[str, Any]:
    db = connect()
    try:
        business_date = _leave_business_date(text)
        context = repo.build_llm_context(db, business_date)
        if not context["shifts"]:
            raise AgentError(f"{business_date} 没有已配置的班次，请确认排班日期。")
        parse_meta: dict[str, Any] = {"source": "fallback", "model": None}
        parse_error = None
        raw_parse: dict[str, Any]
        try:
            result = llm.parse_leave(text, context, employee_hint)
            raw_parse = result["data"]
            parse_meta = {"source": "llm", **result["meta"]}
        except (LLMError, Exception) as exc:  # noqa: BLE001 - 兜底是演示可靠性的一部分
            parse_error = str(exc)
            raw_parse = _fallback_parse(text, context, employee_hint)
            parse_meta = {"source": "fallback", "model": None, "error": parse_error}
        parsed = _normalize_parse(raw_parse, context, employee_hint, text)
        shift = parsed["shift"]
        leave_start = config.local_to_utc(parsed["business_date"], parsed["start_local"])
        leave_end = config.local_to_utc(parsed["business_date"], parsed["end_local"])
        correlation = _correlation()
        started = _now()
        idem = _idem(parsed["employee_id"], parsed["business_date"], parsed["template_code"],
                     text[:80], started[:16])
        store = context["store"]
        db.execute("BEGIN IMMEDIATE")
        try:
            event_id = db.execute("""
                INSERT INTO change_event
                    (event_type, store_id, employee_id, channel, raw_text, payload_json,
                     status, parse_confidence, idempotency_key, occurred_at,
                     correlation_id)
                VALUES ('LEAVE_REQUEST', ?, ?, 'WEB', ?, ?, 'PROCESSING', ?, ?, ?, ?)
            """, (store["store_id"], parsed["employee_id"], text,
                  json_text({**parsed, "parse_meta": parse_meta, "parse_error": parse_error}),
                  parsed["confidence"], idem, config.DEMO_EVENT_TIME, correlation)).lastrowid
            leave_id = db.execute("""
                INSERT INTO leave_request
                    (event_id, employee_id, store_id, leave_type, start_at, end_at,
                     reason_text, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'SUBMITTED')
            """, (event_id, parsed["employee_id"], store["store_id"], parsed["leave_type"],
                  leave_start, leave_end,
                  parsed["reason"])).lastrowid
            case_id = db.execute("""
                INSERT INTO replacement_case
                    (event_id, leave_id, store_id, business_date, status, strategy,
                     ranking_profile_json, summary, opened_at, correlation_id)
                VALUES (?, ?, ?, ?, 'OPEN', 'SEQUENTIAL_FALLBACK', ?, ?, ?, ?)
            """, (event_id, leave_id, store["store_id"], parsed["business_date"],
                  json_text(_weights(db)),
                  f"{parsed['employee_name']} 请假申请待主管审批",
                  started, correlation)).lastrowid
            run_id = _start_run(db, event_id, case_id, "登记请假申请", correlation)
            _step(db, run_id, "TOOL_CALL", "parse_leave_event",
                  {"raw_text": text, "hint": employee_hint}, {"parsed": parsed, "meta": parse_meta})
            _finish_run(db, run_id, "NEED_APPROVAL", "等待主管审批请假")
            _audit(db, correlation, "leave.submit", "LEAVE_REQUEST", leave_id, None,
                   {"status": "SUBMITTED"})
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        return repo.case_detail(db, case_id) or {}
    finally:
        db.close()


def _plan_approved_leave(db, case: dict[str, Any], run_id: int) -> None:
    case_id, event_id, correlation = case["case_id"], case["event_id"], case["correlation_id"]
    parsed = case["payload"]
    shift = parsed["shift"]
    leave_start, leave_end = case["leave_start_at"], case["leave_end_at"]
    gaps = _detect_gaps(db, case_id, shift["shift_id"], leave_start, leave_end)
    requirement_count = one(
        db, "SELECT COUNT(*) AS c FROM shift_requirement WHERE shift_id = ?",
        (shift["shift_id"],))["c"]
    if not gaps:
        # 没有缺口不等于“事件无效”：请假仍然要落库，并向店长区分两种原因
        if requirement_count:
            summary = (f"请假已记录；{parsed['shift_name']}班次岗位配置仍达标，"
                       "无需补位，请店长确认现场安排。")
            reason = "requirements_satisfied"
        else:
            summary = (f"请假已记录；{parsed['shift_name']}班次尚未配置最低岗位需求，"
                       "系统无法评估缺口，建议店长补充岗位标准。")
            reason = "requirements_missing"
        db.execute("""
            UPDATE replacement_case
               SET status = 'RESOLVED', closed_at = ?, summary = ?
             WHERE case_id = ?
        """, (_now(), summary, case_id))
        db.execute("""
            UPDATE change_event SET status = 'COMPLETED', processed_at = ? WHERE event_id = ?
        """, (_now(), event_id))
        _step(db, run_id, "TOOL_CALL", "analyze_gap",
              {"business_date": parsed["business_date"], "shift_id": shift["shift_id"]},
              {"case_id": case_id, "gaps": [], "requirements_configured": requirement_count})
        _step(db, run_id, "DECISION", "determine_no_action",
              {"reason": reason},
              {"summary": summary, "status": "RESOLVED"})
        _finish_run(db, run_id, "SUCCEEDED", summary)
        _audit(db, correlation, "case.no_action", "REPLACEMENT_CASE", case_id,
               None, {"reason": reason, "summary": summary})
        return
    db.execute("UPDATE replacement_case SET status = 'ANALYZING' WHERE case_id = ?", (case_id,))
    weights = _weights(db)
    all_options: list[dict[str, Any]] = []
    for gap in gaps:
        gap["min_count"] = one(db, "SELECT min_count FROM shift_requirement WHERE requirement_id = ?",
                               (gap["requirement_id"],))["min_count"]
        all_options.extend(_persist_options(db, gap, weights))

    pending = None
    single_replacement = len(gaps) == 1 and gaps[0]["gap_count"] == 1
    manual_trim = one(db, """
        SELECT 1 FROM assignment
         WHERE shift_id = ? AND employee_id = ? AND status IN ('PLANNED','CONFIRMED')
           AND planned_start_at < ? AND planned_end_at > ?
           AND ((planned_start_at < ? AND planned_end_at > ?)
             OR (break_minutes > 0 AND (planned_start_at < ? OR planned_end_at > ?)))
    """, (shift["shift_id"], parsed["employee_id"], leave_end, leave_start,
          leave_start, leave_end, leave_start, leave_end))
    supports_slots = single_replacement and relay.applicable(gaps[0]["window_start_at"],
                                                            gaps[0]["window_end_at"])
    other_case = one(db, """SELECT 1 FROM coverage_gap WHERE shift_id = ? AND case_id <> ?
                              AND status = 'NEGOTIATING'""", (shift["shift_id"], case_id))
    joint_single = (
        len(gaps) == 2
        and {g["role_label"] for g in gaps} == {"持证资深咖啡师", "咖啡师"}
        and all(g["gap_count"] == 1 and relay.applicable(g["window_start_at"], g["window_end_at"])
                for g in gaps)
    )
    complex_coverage = any(g["gap_minutes"] != g["window_minutes"] * g["gap_count"] for g in gaps)
    if joint_single and not manual_trim and not complex_coverage:
        db.execute("""
            UPDATE replacement_case
               SET ranking_profile_json = json_set(ranking_profile_json, '$.joint_single', 1)
             WHERE case_id = ?
        """, (case_id,))
    if manual_trim or complex_coverage:
        pass
    elif other_case and all(relay.applicable(g["window_start_at"], g["window_end_at"]) for g in gaps):
        _notify_next_for_case(db, case_id)
        pending = _pending_for_case(db, case_id)
    elif joint_single:
        _notify_next_for_case(db, case_id)
        pending = _pending_for_case(db, case_id)
    elif supports_slots:
        gap = gaps[0]
        _notify_next_for_case(db, case_id)
        pending = _pending_for_case(db, case_id) or _offer_relay(db, case_id, gap)

    escalation_reason = "本地未找到合规补位方案，转店长审批"
    if manual_trim:
        escalation_reason = "请假涉及班中拆分或休息时段，转店长核对"
    elif complex_coverage:
        escalation_reason = "缺口人数随时段变化，转店长协调"
    elif not single_replacement:
        escalation_reason = "班次需协调多项缺口，转店长审批"
    elif not supports_slots:
        escalation_reason = "缺口时长不满足小时粒度或最短连续补位要求，转店长审批"
    if pending is None:
        _escalate_case(db, {"case_id": case_id, "store_id": case["store_id"],
                            "business_date": parsed["business_date"],
                            "correlation_id": correlation, "event_id": event_id},
                       gaps, escalation_reason)
    else:
        db.execute("UPDATE coverage_gap SET status = 'NEGOTIATING' WHERE gap_id = ?",
                   (pending["gap_id"],))

    _step(db, run_id, "TOOL_CALL", "analyze_gap",
          {"business_date": parsed["business_date"], "shift_id": shift["shift_id"]},
          {"case_id": case_id,
           "gaps": [{"gap_id": g["gap_id"], "role": g["role_label"],
                     "missing": g["gap_count"]} for g in gaps]})
    _step(db, run_id, "TOOL_CALL", "rank_candidates",
          {"gaps": [g["gap_id"] for g in gaps]},
          {"options": len(all_options),
           "eligible": sum(1 for o in all_options if o.get("eligibility") == "ELIGIBLE"),
           "optimized_plans": sum(1 for o in all_options
                                  if o.get("score_detail", {}).get("solver", {}).get("method") == "cp_sat")})
    if pending:
        _step(db, run_id, "TOOL_CALL", "notify_candidate",
              {"option_id": pending["option_id"], "employee_id": pending["employee_id"]},
              {"negotiation_id": pending["negotiation_id"], "status": "SENT"})
        _finish_run(db, run_id, "RUNNING", "已定位缺口并通知首选候选人，等待回复")
    else:
        _step(db, run_id, "DECISION", "escalate", {"gaps": gaps},
              {"status": "NEED_APPROVAL"})
        _finish_run(db, run_id, "NEED_APPROVAL", escalation_reason)


def decide_leave(case_id: int, decision: str, comment: str | None = None) -> dict[str, Any]:
    if decision not in {"approve", "reject"}:
        raise AgentError("请假审批操作必须是 approve 或 reject")
    db = connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            case = repo.case_detail(db, case_id)
            if not case or case["leave_status"] != "SUBMITTED":
                raise AgentError("该申请已处理或不存在")
            approved = decision == "approve"
            status = "APPROVED" if approved else "REJECTED"
            now = _now()
            db.execute("""
                UPDATE leave_request SET status = ?, approved_by = ?, approved_at = ?
                 WHERE leave_id = ?
            """, (status, MANAGER_ID if approved else None, now if approved else None, case["leave_id"]))
            _audit(db, case["correlation_id"], f"leave.{decision}", "LEAVE_REQUEST", case["leave_id"],
                   {"status": "SUBMITTED"}, {"status": status, "decided_by": MANAGER_ID, "comment": comment})
            run_id = case["run"]["run_id"]
            _step(db, run_id, "DECISION", "decide_leave", {"decision": decision}, {"status": status})
            if approved:
                _plan_approved_leave(db, case, run_id)
            else:
                db.execute("""
                    UPDATE replacement_case SET status = 'CLOSED', closed_at = ?, summary = '主管已拒绝请假'
                     WHERE case_id = ?
                """, (now, case_id))
                db.execute("""
                    UPDATE change_event SET status = 'COMPLETED', processed_at = ? WHERE event_id = ?
                """, (now, case["event_id"]))
                _finish_run(db, run_id, "SUCCEEDED", "主管已拒绝请假")
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        return repo.case_detail(db, case_id) or {}
    finally:
        db.close()


def reply_to_candidate(case_id: int, option_id: int, reply: str,
                       reason_code: str | None = None, reason_text: str | None = None) -> dict[str, Any]:
    db = connect()
    try:
        reply = reply.lower().strip()
        if reply not in {"accept", "decline"}:
            raise AgentError("回复必须是 accept 或 decline")

        db.execute("BEGIN IMMEDIATE")
        try:
            # 事务内重新读取，避免双击/并发事件造成旧状态操作
            case = repo.case_detail(db, case_id)
            if not case:
                raise AgentError("案件不存在")
            if case["status"] not in {"NEGOTIATING", "PARTIALLY_FILLED"}:
                raise AgentError("当前案件不在协商状态")
            if case["strategy"] == "SPLIT_RELAY":
                db.execute("ROLLBACK")
                return _reply_to_relay(case_id, option_id, reply, reason_code, reason_text)
            pending = case.get("pending")
            if not pending or pending["option_id"] != option_id:
                raise AgentError("该候选项已不是当前待回复项，请刷新后重试")

            negotiation_id = pending["negotiation_id"]
            option = one(db, """
                SELECT o.*, e.name FROM candidate_option o
                  JOIN employee e ON e.employee_id = o.employee_id
                 WHERE o.option_id = ?
            """, (option_id,))
            if not option:
                raise AgentError("候选不存在")
            gap = one(db, "SELECT * FROM coverage_gap WHERE gap_id = ?", (option["gap_id"],))
            employee = one(db, "SELECT * FROM employee WHERE employee_id = ?", (option["employee_id"],))
            run_id = _run_id_for_case(db, case_id)

            if reply == "decline":
                db.execute("""
                    UPDATE negotiation
                       SET status = 'DECLINED', reply_text = ?, decline_reason_code = ?,
                           decline_reason_text = ?, replied_at = ?
                     WHERE negotiation_id = ?
                """, (reason_text or "临时有事，来不了。", reason_code or "UNKNOWN",
                      reason_text or "临时有事", _now(), negotiation_id))
                db.execute("UPDATE candidate_option SET status = 'DECLINED', updated_at = ? WHERE option_id = ?",
                           (_now(), option_id))
                if run_id:
                    _step(db, run_id, "TOOL_CALL", "record_reply",
                          {"option_id": option_id, "reply": "DECLINE", "reason": reason_code},
                          {"next": "reconcile"})
                _reconcile_case(db, case_id)
                db.execute("COMMIT")
                return repo.case_detail(db, case_id) or {}

            # accept 前做两层复核：缺口是否已被其他事件补齐、候选人当前是否仍可用
            cov = _coverage_for_gap(db, gap["gap_id"])
            if gap["status"] == "FILLED" or (cov and cov["gap_count"] == 0):
                db.execute("""
                    UPDATE negotiation SET status = 'CANCELLED', reply_text = ?, replied_at = ?
                     WHERE negotiation_id = ?
                """, ("该缺口已由其他补位覆盖，无需再次安排。", _now(), negotiation_id))
                db.execute("UPDATE candidate_option SET status = 'WITHDRAWN', updated_at = ? WHERE option_id = ?",
                           (_now(), option_id))
                _audit(db, case["correlation_id"], "candidate.expired", "CANDIDATE_OPTION",
                       option_id, None, {"reason": "gap_already_filled"})
                if run_id:
                    _step(db, run_id, "DECISION", "revalidate_candidate",
                          {"option_id": option_id},
                          {"result": "gap_already_filled", "status": "WITHDRAWN"})
                _reconcile_case(db, case_id)
                db.execute("COMMIT")
                return repo.case_detail(db, case_id) or {}

            shift_id = gap["shift_id"]
            eligibility, rule_code, reason = _candidate_state(db, gap["gap_id"], option["employee_id"])
            if (case.get("ranking_profile") or {}).get("joint_single"):
                for other in case["gaps"]:
                    if other["status"] == "FILLED":
                        continue
                    check = _candidate_state(db, other["gap_id"], option["employee_id"])
                    if check[0] != "ELIGIBLE":
                        eligibility, rule_code, reason = check
                        break
            if eligibility != "ELIGIBLE" or _reserved_elsewhere(db, option["employee_id"],
                                                                shift_id, case_id):
                db.execute("""
                    UPDATE negotiation SET status = 'CANCELLED', reply_text = ?, replied_at = ?
                     WHERE negotiation_id = ?
                """, (f"该候选当前已不可用：{reason}", _now(), negotiation_id))
                db.execute("""
                    UPDATE candidate_option
                       SET status = 'WITHDRAWN', block_reason = COALESCE(block_reason, ?),
                           reason_text = COALESCE(reason_text, '') || '；' || ?, updated_at = ?
                     WHERE option_id = ?
                """, (reason, f"接单前复核失败：{reason}", _now(), option_id))
                db.execute("""
                    INSERT INTO rule_evaluation
                        (rule_code, subject_type, subject_id, result, detail_text,
                         snapshot_json, evaluated_at)
                    VALUES ('R-ASSIGN-CONFLICT', 'CANDIDATE', ?, 'FAIL', ?, ?, ?)
                """, (str(option_id), reason,
                      json_text({"employee_id": option["employee_id"],
                                 "gap_id": gap["gap_id"],
                                 "reason": "revalidate_before_assign"}), _now()))
                _audit(db, case["correlation_id"], "candidate.expired", "CANDIDATE_OPTION",
                       option_id, None, {"reason": reason, "rule": rule_code})
                if run_id:
                    _step(db, run_id, "DECISION", "revalidate_candidate",
                          {"option_id": option_id},
                          {"result": "invalid_after_recheck", "reason": reason})
                _reconcile_case(db, case_id)
                db.execute("COMMIT")
                return repo.case_detail(db, case_id) or {}

            db.execute("""
                UPDATE negotiation
                   SET status = 'ACCEPTED', reply_text = ?, replied_at = ?
                 WHERE negotiation_id = ?
            """, ("同意，我按时到岗。", _now(), negotiation_id))
            db.execute("UPDATE candidate_option SET status = 'ACCEPTED', updated_at = ? WHERE option_id = ?",
                       (_now(), option_id))
            change_id = _apply_replacement(db, case, gap, [option])
            if run_id:
                _step(db, run_id, "TOOL_CALL", "record_reply",
                      {"option_id": option_id, "reply": "ACCEPT"}, {"change_id": change_id})
                _step(db, run_id, "TOOL_CALL", "apply_schedule_change",
                      {"case_id": case_id, "option_id": option_id},
                      {"change_id": change_id})
            # 关键：同一时段的其它案件需要重新评估，释放/顺延重复候选人
            _reconcile_shift_cases(db, shift_id)
            _reconcile_case(db, case_id)
            db.execute("COMMIT")

            result = repo.case_detail(db, case_id) or {}
            try:
                change = repo.change_detail(db, change_id)
                narr = llm.narrate_change({
                    "case": {"business_date": case["business_date"],
                             "store": case["store_id"]},
                    "change": {k: change[k] for k in
                               ("title", "cost_before_cents", "cost_after_cents",
                                "cost_delta_cents", "minutes_delta")},
                    "basis": change.get("basis"),
                    "candidate": {"employee_id": option["employee_id"],
                                  "name": employee["name"]},
                })
                if narr.get("text"):
                    db.execute("""
                        UPDATE schedule_change
                           SET basis_json = json_set(basis_json, '$.llm_narrative', ?)
                         WHERE change_id = ?
                    """, (narr["text"], change_id))
                    result = repo.case_detail(db, case_id) or result
                    result["llm_narrative"] = narr["text"]
            except Exception:
                pass
            return result
        except Exception:
            db.execute("ROLLBACK")
            raise
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 场景三：多名核心咖啡师同时请假 → 应急预案 + 审批
# ---------------------------------------------------------------------------
def _reply_to_relay(case_id: int, option_id: int, reply: str,
                       reason_code: str | None = None, reason_text: str | None = None) -> dict[str, Any]:
    db = connect()
    try:
        case = repo.case_detail(db, case_id)
        if not case:
            raise AgentError("案件不存在")
        if case["status"] not in {"NEGOTIATING", "PARTIALLY_FILLED"}:
            raise AgentError("当前案件不在协商状态")
        pending = case.get("pending")
        if not pending or pending["option_id"] != option_id:
            raise AgentError("该候选当前不在等待回复状态")

        reply = reply.lower().strip()
        if reply not in {"accept", "decline"}:
            raise AgentError("回复必须是 accept 或 decline")
        negotiation_id = pending["negotiation_id"]
        option = one(db, """
            SELECT o.*, e.name FROM candidate_option o
              JOIN employee e ON e.employee_id = o.employee_id
             WHERE o.option_id = ?
        """, (option_id,))
        if not option:
            raise AgentError("候选不存在")
        gap = one(db, "SELECT * FROM coverage_gap WHERE gap_id = ?", (option["gap_id"],))
        employee = one(db, "SELECT * FROM employee WHERE employee_id = ?", (option["employee_id"],))

        db.execute("BEGIN IMMEDIATE")
        try:
            sent = one(db, """
                SELECT n.negotiation_id
                  FROM negotiation n JOIN candidate_option o ON o.option_id = n.option_id
                 WHERE n.negotiation_id = ? AND n.status = 'SENT' AND o.status = 'NOTIFIED'
            """, (negotiation_id,))
            if not sent:
                raise AgentError("候补状态已变化，请刷新案件")
            split = case["strategy"] == "SPLIT_RELAY"
            if reply == "accept":
                live_gaps = db.execute("""
                    SELECT requirement_id, gap_count FROM v_shift_requirement_coverage
                     WHERE shift_id = ? AND gap_count > 0
                """, (gap["shift_id"],)).fetchall()
                if [(g["requirement_id"], g["gap_count"]) for g in live_gaps] != [(gap["requirement_id"], 1)]:
                    raise AgentError("班次缺口已变化，请重新评估后再确认")
                if split:
                    if failure := relay.member_failure(db, gap["gap_id"], option):
                        raise AgentError(f"确认前合规复查未通过：{failure}")
                else:
                    fresh = next((row for row in rules.candidate_rows(db, gap["gap_id"])
                                  if row["employee_id"] == option["employee_id"]), None)
                    if fresh is None:
                        raise AgentError("当前候补已不在可用员工名单中")
                    eligibility, _, block_reason = rules.judge_candidate(fresh)
                    if eligibility != "ELIGIBLE":
                        raise AgentError(f"确认前合规复查未通过：{block_reason}")
                db.execute("""
                    UPDATE negotiation
                       SET status = 'ACCEPTED', reply_text = ?, replied_at = ?
                     WHERE negotiation_id = ?
                """, ("同意，我按时到岗。", _now(), negotiation_id))
                db.execute("UPDATE candidate_option SET status = 'ACCEPTED', updated_at = ? WHERE option_id = ?",
                           (_now(), option_id))
                run_id = _run_id_for_case(db, case_id)
                options = _relay_options(db, case) if split else [option]
                waiting = next((item for item in options if item["status"] == "RANKED"), None)
                if waiting is not None:
                    next_pending = _notify_option(db, case_id, gap, waiting)
                    db.execute("UPDATE replacement_case SET status = 'PARTIALLY_FILLED' WHERE case_id = ?",
                               (case_id,))
                    if run_id:
                        _step(db, run_id, "TOOL_CALL", "record_reply",
                              {"option_id": option_id, "reply": "ACCEPT"},
                              {"next": next_pending["employee_id"], "awaiting_relay": True})
                    db.execute("COMMIT")
                    return repo.case_detail(db, case_id) or {}
                if split:
                    if any(item["status"] != "ACCEPTED" for item in options):
                        raise AgentError("接力成员尚未全部确认")
                    for item in options:
                        if item["option_id"] != option_id and (failure := relay.member_failure(db, gap["gap_id"], item)):
                            raise AgentError(f"接力成员 {item['employee_id']} 合规复查未通过：{failure}")
                change_id = _apply_replacement(db, case, gap, options)
                _reconcile_case(db, case_id)
                if run_id:
                    _step(db, run_id, "TOOL_CALL", "record_reply",
                          {"option_id": option_id, "reply": "ACCEPT"}, {"change_id": change_id})
                    _step(db, run_id, "TOOL_CALL", "apply_schedule_change",
                          {"case_id": case_id, "option_id": option_id},
                          {"change_id": change_id})
                    _finish_run(db, run_id, "SUCCEEDED", "候选人接受，排班已更新，变更单已生成")
                db.execute("COMMIT")
                result = repo.case_detail(db, case_id) or {}
                # 提交后再生成 LLM 说明，避免长事务
                try:
                    change = repo.change_detail(db, change_id)
                    narr = llm.narrate_change({
                        "case": {"business_date": case["business_date"],
                                 "store": case["store_id"]},
                        "change": {k: change[k] for k in
                                   ("title", "cost_before_cents", "cost_after_cents",
                                    "cost_delta_cents", "minutes_delta")},
                        "basis": change.get("basis"),
                        "candidate": {"employee_id": option["employee_id"],
                                      "name": employee["name"]},
                    })
                    if narr.get("text"):
                        db.execute("""
                            UPDATE schedule_change
                               SET basis_json = json_set(basis_json, '$.llm_narrative', ?)
                             WHERE change_id = ?
                        """, (narr["text"], change_id))
                        result = repo.case_detail(db, case_id) or result
                        result["llm_narrative"] = narr["text"]
                except Exception:
                    pass
                return result

            # decline
            db.execute("""
                UPDATE negotiation
                   SET status = 'DECLINED', reply_text = ?, decline_reason_code = ?,
                       decline_reason_text = ?, replied_at = ?
                 WHERE negotiation_id = ?
            """, (reason_text or "临时有事，来不了。", reason_code or "UNKNOWN",
                  reason_text or "临时有事", _now(), negotiation_id))
            db.execute("UPDATE candidate_option SET status = 'DECLINED', updated_at = ? WHERE option_id = ?",
                       (_now(), option_id))
            nxt = None if split else _next_eligible_option(db, gap["gap_id"], option["rank_no"])
            pending = (_notify_option(db, case_id, gap, nxt) if nxt
                       else _offer_relay(db, case_id, gap))
            run_id = _run_id_for_case(db, case_id)
            if run_id:
                _step(db, run_id, "TOOL_CALL", "record_reply",
                      {"option_id": option_id, "reply": "DECLINE", "reason": reason_code},
                      {"next": pending["employee_id"] if pending else None})
            if pending:
                if run_id:
                    _step(db, run_id, "TOOL_CALL", "notify_candidate",
                          {"option_id": pending["option_id"], "employee_id": pending["employee_id"]},
                          {"negotiation_id": pending["negotiation_id"], "status": "SENT"})
                    _finish_run(db, run_id, "RUNNING", f"{employee['name']} 拒绝，已顺延下一位")
                db.execute("COMMIT")
                return repo.case_detail(db, case_id) or {}

            # 候选耗尽：升级审批
            _escalate_case(db, case, [{"gap_id": gap["gap_id"], "role_label": "咖啡师",
                                       "gap_count": gap["gap_count"],
                                       "window_minutes": int(round((
                                           datetime.strptime(gap["window_end_at"], "%Y-%m-%dT%H:%M:%SZ")
                                           - datetime.strptime(gap["window_start_at"], "%Y-%m-%dT%H:%M:%SZ")
                                       ).total_seconds() / 60))}],
                           "候补拒绝后未找到完整补位方案，转店长审批", severity="CRITICAL")
            if run_id:
                _step(db, run_id, "DECISION", "escalate", {"reason": "候选耗尽"},
                      {"status": "NEED_APPROVAL"})
                _finish_run(db, run_id, "NEED_APPROVAL", "未找到完整补位方案，已升级审批")
            db.execute("COMMIT")
            return repo.case_detail(db, case_id) or {}
        except Exception:
            db.execute("ROLLBACK")
            raise
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 场景三：多名核心咖啡师同时请假 → 应急预案 + 审批
# ---------------------------------------------------------------------------

def start_extreme_scenario() -> dict[str, Any]:
    db = connect()
    try:
        context = repo.build_llm_context(db)
        store = context["store"]
        shift = next(s for s in context["shifts"]
                     if s["template_code"] == "MORNING"
                     and s["business_date"] == config.DEMO_BUSINESS_DATE)
        correlation = _correlation()
        started = _now()
        weights = _weights(db)
        db.execute("BEGIN IMMEDIATE")
        try:
            event_ids = {}
            leave_ids = {}
            for emp in ("EMP001", "EMP009"):
                event_id = db.execute("""
                    INSERT INTO change_event
                        (event_type, store_id, employee_id, channel, raw_text, payload_json,
                         status, parse_confidence, idempotency_key, occurred_at, correlation_id)
                    VALUES ('LEAVE_REQUEST', ?, ?, 'WEB', ?, ?, 'PROCESSING', 0.9, ?, ?, ?)
                """, (store["store_id"], emp,
                      f"{emp} 明早临时来不了，需要请假。",
                      json_text({"employee_id": emp, "business_date": config.DEMO_BUSINESS_DATE,
                                 "template_code": "MORNING", "reason": "突发情况",
                                 "confidence": 0.99,
                                 "parse_meta": {"source": "preset", "note": "场景三预设事件"},
                                 "source": "extreme-preset"}),
                      _idem(emp, "extreme", started[:15]), config.DEMO_EVENT_TIME,
                      correlation)).lastrowid
                leave_id = db.execute("""
                    INSERT INTO leave_request
                        (event_id, employee_id, store_id, leave_type, start_at, end_at,
                         reason_text, status, approved_by, approved_at)
                    VALUES (?, ?, ?, 'EMERGENCY', ?, ?, '突发情况', 'APPROVED', ?, ?)
                """, (event_id, emp, store["store_id"],
                      config.local_to_utc(config.DEMO_BUSINESS_DATE, shift["start_local"]),
                      config.local_to_utc(config.DEMO_BUSINESS_DATE, shift["end_local"]),
                      MANAGER_ID, config.DEMO_EVENT_TIME)).lastrowid
                event_ids[emp] = event_id
                leave_ids[emp] = leave_id

            case_id = db.execute("""
                INSERT INTO replacement_case
                    (event_id, leave_id, store_id, business_date, status, strategy,
                     ranking_profile_json, summary, opened_at, correlation_id)
                VALUES (?, ?, ?, ?, 'OPEN', 'MIXED', ?, ?, ?, ?)
            """, (event_ids["EMP001"], leave_ids["EMP001"], store["store_id"],
                  config.DEMO_BUSINESS_DATE, json_text(weights),
                  "两名核心咖啡师同时请假，合规人力不足", started, correlation)).lastrowid
            gaps = _detect_gaps(db, case_id, shift["shift_id"])
            db.execute("UPDATE replacement_case SET status = 'ANALYZING' WHERE case_id = ?", (case_id,))
            all_options = []
            for gap in gaps:
                all_options.extend(_persist_options(db, gap, weights))

            senior_gap = next((g for g in gaps if "资深" in g["role_label"]), None)
            barista_gap = next((g for g in gaps if g["role_label"] == "咖啡师"), None)
            local_senior = [o for o in all_options
                            if o["gap_id"] == (senior_gap or {}).get("gap_id")
                            and o.get("eligibility") == "ELIGIBLE"]
            plan_actions = {
                "borrow_employees": ["EMP011"],
                "local_backfill": ([{"gap_id": barista_gap["gap_id"], "employee_id": "EMP008"}]
                                   if barista_gap else []),
                "menu_simplify": ["暂停手冲与特调等复杂饮品", "仅保留美式/拿铁/卡布等标准出品"],
                "note": "跨店借调持证资深咖啡师 EMP011；本地 EMP008 补咖啡师缺口；供应降级兜底",
            }
            # 预案“净增成本”估算：移除请假员工排班的边际节省 + 两名补位员工边际成本 + 借调补贴
            old_emp001 = one(db, """SELECT * FROM assignment WHERE shift_id = ? AND employee_id = 'EMP001'
                                     AND status IN ('PLANNED','CONFIRMED')""", (shift["shift_id"],))
            old_week = _weekly_load(db, "EMP001")
            removed_emp001 = rules.marginal_cost_from(
                old_week["hourly_rate_cents"], old_week["assigned_minutes"],
                -(old_emp001["planned_minutes"] if old_emp001 else 240),
                old_week["weekly_regular_minutes"], old_week["overtime_multiplier"]) if old_week else 0
            add_011 = rules.marginal_cost_from(3200, 0, 240, 2400, 1.5)
            emp008_week = _weekly_load(db, "EMP008")
            add_008 = rules.marginal_cost_from(
                emp008_week["hourly_rate_cents"], emp008_week["assigned_minutes"], 240,
                emp008_week["weekly_regular_minutes"], emp008_week["overtime_multiplier"]) if emp008_week else 8400
            plan_actions["cost_note"] = "净增成本按“移除请假排班 + 两名补位 + 交通补贴”估算"
            plan_cost = max(0, removed_emp001 + add_011 + add_008 + 5000)
            plan = _escalate_case(
                db,
                {"case_id": case_id, "store_id": store["store_id"],
                 "business_date": config.DEMO_BUSINESS_DATE,
                 "correlation_id": correlation, "event_id": event_ids["EMP001"]},
                gaps,
                "本地无可用持证资深咖啡师，禁止违规排班，转店长审批",
                severity="CRITICAL",
                actions=plan_actions,
                cost_estimate_cents=plan_cost,
            )
            loan_id = db.execute("""
                INSERT INTO inter_store_loan
                    (plan_id, employee_id, from_store_id, to_store_id, start_at, end_at,
                     transport_subsidy_cents, status, note)
                VALUES (?, 'EMP011', 'SZ-FT-02', ?, ?, ?, 5000, 'REQUESTED',
                        '跨店借调，待店长审批后确认')
            """, (plan["plan_id"], store["store_id"], shift["start_at"], shift["end_at"])).lastrowid

            run_id = _start_run(db, event_ids["EMP001"], case_id,
                                "处理多名核心咖啡师同时请假", correlation)
            _step(db, run_id, "TOOL_CALL", "analyze_gap",
                  {"business_date": config.DEMO_BUSINESS_DATE, "scenario": "extreme"},
                  {"case_id": case_id, "gaps": [
                      {"gap_id": g["gap_id"], "role": g["role_label"], "missing": g["gap_count"]}
                      for g in gaps]})
            _step(db, run_id, "TOOL_CALL", "rank_candidates",
                  {"gaps": [g["gap_id"] for g in gaps]},
                  {"local_senior_eligible": len(local_senior), "options": len(all_options)})
            _step(db, run_id, "DECISION", "create_emergency_plan",
                  {"reason": "local_compliant_solution_missing"},
                  {"plan_id": plan["plan_id"], "approval_id": plan["approval_id"],
                   "loan_id": loan_id, "status": "NEED_APPROVAL"})
            _finish_run(db, run_id, "NEED_APPROVAL",
                        "本地无合规资深候选，已生成跨店借调+简化菜单预案，待店长审批")
            db.execute("UPDATE change_event SET status = 'COMPLETED' WHERE event_id IN (?, ?)",
                       (event_ids["EMP001"], event_ids["EMP009"]))
            _audit(db, correlation, "plan.request", "EMERGENCY_PLAN", plan["plan_id"], None,
                   {"approval_id": plan["approval_id"], "shortage": len(gaps)})
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise

        # LLM 生成面向店长的说明
        try:
            detail = repo.case_detail(db, case_id)
            narr = llm.narrate_extreme({
                "case": {"business_date": config.DEMO_BUSINESS_DATE,
                         "event": "EMP001 + EMP009 同时请假"},
                "gaps": detail["gaps"] if detail else [],
                "plan": detail["plan"] if detail else {},
                "local_candidates": [{"employee_id": o["employee_id"],
                                      "eligibility": o["eligibility"],
                                      "reason": o.get("block_reason") or o.get("reason_text")}
                                     for o in (detail or {}).get("candidates", [])],
            })
            if narr.get("text"):
                db.execute("""
                    UPDATE emergency_plan
                       SET risk_text = ?, actions_json = json_set(actions_json, '$.llm_narrative', ?)
                     WHERE plan_id = ?
                """, (narr["text"], narr["text"], plan["plan_id"]))
                run_id = _run_id_for_case(db, case_id)
                if run_id:
                    _step(db, run_id, "LLM", "narrate_extreme", {"case_id": case_id},
                          {"text": narr["text"]}, latency_ms=(narr.get("meta") or {}).get("latency_ms"))
        except Exception:
            pass
        return repo.case_detail(db, case_id) or {}
    finally:
        db.close()


def decide_approval(approval_id: int, decision: str, comment: str | None = None) -> dict[str, Any]:
    db = connect()
    try:
        approval = one(db, "SELECT * FROM approval WHERE approval_id = ?", (approval_id,))
        if not approval:
            raise AgentError("审批单不存在")
        if approval["status"] != "PENDING":
            raise AgentError("该审批单已处理")
        if decision not in {"approve", "reject"}:
            raise AgentError("审批动作必须是 approve 或 reject")
        plan = one(db, "SELECT * FROM emergency_plan WHERE plan_id = ?", (approval["subject_id"],))
        if not plan:
            raise AgentError("应急预案不存在")
        case = repo.case_detail(db, plan["case_id"])
        if not case:
            raise AgentError("案件不存在")
        decision_label = "APPROVED" if decision == "approve" else "REJECTED"
        db.execute("BEGIN IMMEDIATE")
        try:
            changed = db.execute("""
                UPDATE approval SET status = ?, decision_comment = ?, decided_at = ?
                 WHERE approval_id = ? AND status = 'PENDING'
            """, (decision_label, comment or "", _now(), approval_id))
            if changed.rowcount != 1:
                raise AgentError("该审批单已处理")
            run_id = _run_id_for_case(db, plan["case_id"])
            if decision == "reject":
                db.execute("UPDATE emergency_plan SET status = 'REJECTED', decided_at = ? WHERE plan_id = ?",
                           (_now(), plan["plan_id"]))
                db.execute("UPDATE replacement_case SET status = 'CLOSED', closed_at = ? WHERE case_id = ?",
                           (_now(), plan["case_id"]))
                db.execute("UPDATE inter_store_loan SET status = 'DECLINED' WHERE plan_id = ?",
                           (plan["plan_id"],))
                _audit(db, case["correlation_id"], "approval.reject", "EMERGENCY_PLAN",
                       plan["plan_id"], {"status": "PENDING"}, {"status": "REJECTED"})
                if run_id:
                    _step(db, run_id, "DECISION", "decide_approval",
                          {"approval_id": approval_id, "decision": "REJECTED"},
                          {"comment": comment})
                    _finish_run(db, run_id, "SUCCEEDED", "店长驳回预案，案件关闭")
                db.execute("COMMIT")
                return repo.case_detail(db, plan["case_id"]) or {}

            if not one(db, "SELECT 1 FROM inter_store_loan WHERE plan_id = ? AND status = 'REQUESTED'",
                       (plan["plan_id"],)):
                summary = "已记录店长审批，等待人工协调补位"
                db.execute("UPDATE emergency_plan SET status = 'APPROVED', decided_at = ? WHERE plan_id = ?",
                           (_now(), plan["plan_id"]))
                db.execute("UPDATE replacement_case SET summary = ? WHERE case_id = ?",
                           (summary, plan["case_id"]))
                _audit(db, case["correlation_id"], "approval.approve", "EMERGENCY_PLAN",
                       plan["plan_id"], {"status": "PENDING"}, {"status": "APPROVED", "manual": True})
                if run_id:
                    _step(db, run_id, "DECISION", "decide_approval",
                          {"approval_id": approval_id, "decision": "APPROVED"}, {"manual": True})
                    _finish_run(db, run_id, "RUNNING", summary)
                db.execute("COMMIT")
                return repo.case_detail(db, plan["case_id"]) or {}

            # approve：执行借调 + 本地补位
            db.execute("UPDATE emergency_plan SET status = 'APPROVED', decided_at = ? WHERE plan_id = ?",
                       (_now(), plan["plan_id"]))
            db.execute("UPDATE inter_store_loan SET status = 'APPROVED' WHERE plan_id = ?",
                       (plan["plan_id"],))
            shift = one(db, "SELECT * FROM shift WHERE shift_id = (SELECT shift_id FROM coverage_gap WHERE case_id = ? LIMIT 1)",
                        (plan["case_id"],))
            period_id = _period_id(db, case["store_id"])
            cost_before = _schedule_cost(db, period_id)
            leave_emp = one(db, "SELECT employee_id FROM leave_request WHERE leave_id = ?", (case["leave_id"],))
            old = one(db, """SELECT * FROM assignment
                              WHERE shift_id = ? AND employee_id = ?
                                AND status IN ('PLANNED','CONFIRMED')""",
                      (shift["shift_id"], leave_emp["employee_id"]))
            old_week = _weekly_load(db, leave_emp["employee_id"]) if old else None
            try:
                plan_actions = json.loads(plan["actions_json"]) if plan["actions_json"] else {}
            except json.JSONDecodeError:
                plan_actions = {}
            wanted: list[tuple[str, str]] = []
            for emp_id in plan_actions.get("borrow_employees", []):
                wanted.append((emp_id, "BORROW"))
            for item in plan_actions.get("local_backfill", []):
                emp_id = item.get("employee_id") if isinstance(item, dict) else item
                if emp_id:
                    wanted.append((emp_id, "REPLACEMENT"))
            # 去重
            wanted = list(dict.fromkeys(wanted))
            weeks_before = {emp_id: _weekly_load(db, emp_id) for emp_id, _source in wanted}
            if old:
                db.execute("UPDATE assignment SET status = 'REPLACED', updated_at = ? WHERE assignment_id = ?",
                           (_now(), old["assignment_id"]))
            added = []
            skipped = []
            for emp_id, source in wanted:
                emp = one(db, "SELECT * FROM employee WHERE employee_id = ?", (emp_id,))
                if not emp:
                    skipped.append((emp_id, "员工不存在"))
                    continue
                already = one(db, """
                    SELECT 1 FROM assignment
                     WHERE shift_id = ? AND employee_id = ?
                       AND status IN ('PLANNED','CONFIRMED') LIMIT 1
                """, (shift["shift_id"], emp_id))
                if already:
                    skipped.append((emp_id, "已在该班次"))
                    continue
                aid = db.execute("""
                    INSERT INTO assignment
                        (shift_id, employee_id, planned_start_at, planned_end_at,
                         break_minutes, planned_minutes, hourly_rate_cents_snapshot,
                         employment_type_snapshot, status, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CONFIRMED', ?)
                """, (shift["shift_id"], emp_id, shift["start_at"], shift["end_at"],
                      shift["break_minutes"], 240, emp["hourly_rate_cents"],
                      emp["employment_type"], source)).lastrowid
                added.append((emp_id, aid, emp))
            cost_after = _schedule_cost(db, period_id)
            cost_delta = cost_after["total_cost_cents"] - cost_before["total_cost_cents"]
            minutes_delta = cost_after["total_minutes"] - cost_before["total_minutes"]
            change_id = db.execute("""
                INSERT INTO schedule_change
                    (case_id, store_id, change_type, status, business_date, title,
                     reason_text, basis_json, cost_before_cents, cost_after_cents,
                     cost_delta_cents, minutes_before, minutes_after, minutes_delta,
                     created_by)
                VALUES (?, ?, 'BORROW_STAFF', 'APPLIED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'MANAGER')
            """, (plan["case_id"], case["store_id"], case["business_date"],
                  "应急预案执行：跨店借调 + 本地补位",
                  "店长批准应急预案，执行跨店借调与本地补位",
                  json_text({"approval_id": approval_id, "plan_id": plan["plan_id"],
                             "actions": json.loads(plan["actions_json"]) if plan["actions_json"] else {}}),
                  cost_before["total_cost_cents"], cost_after["total_cost_cents"], cost_delta,
                  cost_before["total_minutes"], cost_after["total_minutes"], minutes_delta)).lastrowid
            # 变更明细：移除原请假员工排班 + 新增借调/补位
            item_delta = 0
            if old:
                removed = rules.marginal_cost_from(
                    old_week["hourly_rate_cents"], old_week["assigned_minutes"],
                    -old["planned_minutes"], old_week["weekly_regular_minutes"],
                    old_week["overtime_multiplier"]) if old_week else 0
                item_delta += removed
                db.execute("""
                    INSERT INTO change_item
                        (change_id, action, shift_id, employee_id, assignment_id,
                         minutes_delta, cost_delta_cents, explanation, before_json)
                    VALUES (?, 'REMOVE', ?, ?, ?, ?, ?, ?, ?)
                """, (change_id, shift["shift_id"], leave_emp["employee_id"], old["assignment_id"],
                      -old["planned_minutes"], removed, "原请假员工排班移除",
                      json_text({"employee_id": leave_emp["employee_id"]})))
                db.execute("UPDATE assignment SET change_id = ? WHERE assignment_id = ?",
                           (change_id, old["assignment_id"]))
            for emp_id, aid, emp in added:
                week = weeks_before.get(emp_id)
                add_cost = rules.marginal_cost_from(
                    week["hourly_rate_cents"], week["assigned_minutes"], 240,
                    week["weekly_regular_minutes"], week["overtime_multiplier"]) if week else 0
                item_delta += add_cost
                db.execute("""
                    INSERT INTO change_item
                        (change_id, action, shift_id, employee_id, assignment_id,
                         minutes_delta, cost_delta_cents, explanation, after_json)
                    VALUES (?, 'ADD', ?, ?, ?, ?, ?, ?, ?)
                """, (change_id, shift["shift_id"], emp_id, aid, 240, add_cost,
                      "应急预案执行补位", json_text({"employee_id": emp_id})))
            if item_delta != cost_delta:
                raise AgentError(f"应急预案变更明细增量({item_delta}) != 头部增量({cost_delta})")
            db.execute("UPDATE schedule_change SET basis_json = json_set(basis_json, '$.actions', ?) WHERE change_id = ?",
                       (json_text(plan_actions), change_id))
            # 只把实际达到覆盖的缺口标记为已补齐，避免审批动作“假装”补齐
            gaps = db.execute("""
                SELECT g.gap_id, g.gap_minutes, g.window_start_at, g.window_end_at,
                       r.role_label
                  FROM coverage_gap g
                  JOIN shift_requirement r ON r.requirement_id = g.requirement_id
                 WHERE g.case_id = ? ORDER BY g.seq
            """, (plan["case_id"],)).fetchall()
            unfilled = []
            for gap in gaps:
                cov = _coverage_for_gap(db, gap["gap_id"])
                if cov and cov["gap_count"] == 0:
                    db.execute("""
                        UPDATE coverage_gap SET status = 'FILLED', covered_minutes = gap_minutes,
                               resolved_change_id = ?, resolved_at = ? WHERE gap_id = ?
                    """, (change_id, _now(), gap["gap_id"]))
                else:
                    unfilled.append(gap)
                    db.execute("UPDATE coverage_gap SET status = 'ESCALATED' WHERE gap_id = ?",
                               (gap["gap_id"],))
            if unfilled:
                summary = (f"店长批准应急预案，已执行补位；仍有 {len(unfilled)} 个缺口需人工处理："
                           + "、".join(g["role_label"] for g in unfilled))
                db.execute("""
                    UPDATE replacement_case SET status = 'PARTIALLY_FILLED', closed_at = ?, summary = ?
                     WHERE case_id = ?
                """, (_now(), summary, plan["case_id"]))
            else:
                db.execute("""
                    UPDATE replacement_case SET status = 'RESOLVED', closed_at = ?, summary = ?
                     WHERE case_id = ?
                """, (_now(), "店长批准应急预案，跨店借调与本地补位已执行", plan["case_id"]))
            db.execute("UPDATE change_event SET status = 'COMPLETED', processed_at = ? WHERE event_id = ?",
                       (_now(), case["event_id"]))
            db.execute("UPDATE emergency_plan SET status = 'EXECUTED', executed_at = ? WHERE plan_id = ?",
                       (_now(), plan["plan_id"]))
            for emp_id, aid, _ in added:
                db.execute("UPDATE assignment SET change_id = ? WHERE assignment_id = ?", (change_id, aid))
            if skipped:
                _audit(db, case["correlation_id"], "plan.skip_occupied_employee", "EMERGENCY_PLAN",
                       plan["plan_id"], None, {"skipped": [{"employee_id": e, "reason": r}
                                                          for e, r in skipped]})
            _audit(db, case["correlation_id"], "approval.approve", "EMERGENCY_PLAN",
                   plan["plan_id"], {"status": "PENDING"}, {"status": "APPROVED"})
            _audit(db, case["correlation_id"], "change.apply", "SCHEDULE_CHANGE", change_id,
                   None, {"cost_delta_cents": cost_delta, "type": "BORROW_STAFF"})
            if run_id:
                _step(db, run_id, "DECISION", "decide_approval",
                      {"approval_id": approval_id, "decision": "APPROVED"},
                      {"change_id": change_id, "cost_delta_cents": cost_delta,
                       "unfilled": len(unfilled)})
                _finish_run(db, run_id, "SUCCEEDED",
                            "店长批准预案，已执行" if not unfilled else "店长批准预案，仍有缺口需人工处理")
            db.execute("COMMIT")
            try:
                change = repo.change_detail(db, change_id)
                narr = llm.narrate_change({
                    "case": {"business_date": case["business_date"]},
                    "change": {k: change[k] for k in
                               ("title", "cost_before_cents", "cost_after_cents",
                                "cost_delta_cents", "minutes_delta")},
                    "basis": change.get("basis"),
                })
                if narr.get("text"):
                    db.execute("UPDATE schedule_change SET basis_json = json_set(basis_json, '$.llm_narrative', ?) WHERE change_id = ?",
                               (narr["text"], change_id))
            except Exception:
                pass
            return repo.case_detail(db, plan["case_id"]) or {}
        except Exception:
            db.execute("ROLLBACK")
            raise
    finally:
        db.close()


def auto_scenario1() -> dict[str, Any]:
    case = start_leave_event("店长，我明早有课，周六早班（7点到11点）来不了了，能请个假吗？",
                             "EMP002")
    case = decide_leave(case["case_id"], "approve", "演示：主管同意请假")
    pending = case.get("pending")
    if pending:
        case = reply_to_candidate(case["case_id"], pending["option_id"], "decline",
                                  "CLASS", "明早有课，来不了")
    pending = case.get("pending")
    if pending:
        case = reply_to_candidate(case["case_id"], pending["option_id"], "accept")
    return case


def start_relay_demo() -> dict[str, Any]:
    """Configure the seed candidates for a two-part morning handoff."""
    db = connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("""
            INSERT INTO availability
                (employee_id, specific_date, start_time, end_time, availability_type, reason)
            VALUES (?, ?, ?, ?, 'UNAVAILABLE', '分时接力演示')
        """, [
            ("EMP008", config.DEMO_BUSINESS_DATE, "09:00", "11:00"),
            ("EMP009", config.DEMO_BUSINESS_DATE, "07:00", "09:00"),
        ])
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    finally:
        db.close()
    case = start_leave_event("店长，我周六早班能请个假吗？", "EMP002")
    return decide_leave(case["case_id"], "approve", "演示：主管同意请假")
