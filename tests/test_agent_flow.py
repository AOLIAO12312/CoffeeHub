"""无浏览器的智能体主链路回归测试（LLM 降级为规则解析，保证离线可跑）。"""
from __future__ import annotations

import os

os.environ["LLM_ENABLED"] = "false"

from coffeehub import agent, db, repo  # noqa: E402


def _reset():
    db.init_db(reset=True)
    conn = db.connect()
    try:
        return repo.dashboard(conn)
    finally:
        conn.close()


def test_scenario1_decline_then_accept(approved_leave):
    _reset()
    case = approved_leave(
        "店长，我明早有课，周六早班（7点到11点）来不了了，能请个假吗？",
        "EMP002",
    )
    assert case["status"] == "NEGOTIATING"
    assert case["pending"]["employee_name"] == "孙丽"

    blocked = {o["employee_id"]: o for o in case["candidates"]}
    assert blocked["EMP003"]["eligibility"] == "BLOCKED"
    assert blocked["EMP003"]["blocked_rule_code"] == "R-LABOR-WEEKLY-CAP"

    pending = case["pending"]
    case = agent.reply_to_candidate(case["case_id"], pending["option_id"], "decline",
                                    "CLASS", "明早有课，来不了")
    assert case["pending"]["employee_name"] == "吴强"

    pending = case["pending"]
    case = agent.reply_to_candidate(case["case_id"], pending["option_id"], "accept")
    assert case["status"] == "RESOLVED"
    assert case["change"]["cost_delta_cents"] == 6800
    assert all(g["status"] == "FILLED" for g in case["gaps"])

    conn = db.connect()
    try:
        coverage = repo.dashboard(conn)["shifts"][0]["gap_count"]
    finally:
        conn.close()
    assert coverage == 0


def test_scenario3_emergency_and_approval():
    _reset()
    case = agent.start_extreme_scenario()
    assert case["status"] == "ESCALATED"
    assert case["plan"]["status"] == "PENDING_APPROVAL"
    assert case["plan"]["approval"]["status"] == "PENDING"
    assert case["plan"]["loans"][0]["employee_id"] == "EMP011"

    approval_id = case["plan"]["approval"]["approval_id"]
    case = agent.decide_approval(approval_id, "approve", "同意，优先保障早高峰")
    assert case["status"] == "RESOLVED"
    assert case["plan"]["status"] == "EXECUTED"
    assert case["change"]["cost_delta_cents"] == 2000
    assert all(g["status"] == "FILLED" for g in case["gaps"])


def test_emp010_midday_leave_creates_cashier_gap(approved_leave):
    """EMP010 郑爽周六中午请假：午间配置了 1 名收银，应该产生收银缺口并找到 EMP007。"""
    _reset()
    case = approved_leave("店长，我周六中午能请个假吗？", "EMP010")
    assert case["status"] == "NEGOTIATING"
    assert len(case["gaps"]) == 1
    assert case["gaps"][0]["role_label"] == "收银点单"
    assert case["pending"]["employee_name"] == "周杰"

    pending = case["pending"]
    case = agent.reply_to_candidate(case["case_id"], pending["option_id"], "accept")
    assert case["status"] == "RESOLVED"
    assert case["change"]["cost_delta_cents"] == 16000
    assert [i["employee_id"] for i in case["change"]["items"]] == ["EMP010", "EMP007"]


def test_no_gap_leave_is_still_recorded(approved_leave):
    """请假不影响最低配置时，不应 400 丢弃事件；应记录请假并给出‘无需补位’原因。"""
    _reset()
    case = approved_leave("店长，我周六早班能请个假吗？", "EMP010")
    assert case["status"] == "RESOLVED"
    assert case["gaps"] == []
    assert "无需补位" in (case["summary"] or "")

    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM change_event").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) AS c FROM leave_request").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) AS c FROM replacement_case").fetchone()["c"] == 1
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'case.no_action'"
        ).fetchone()["c"] == 1
    finally:
        conn.close()


def test_two_simultaneous_leaves_do_not_double_book_candidate(approved_leave):
    """两次请假同时存在时，不能把同一候选人同时通知给两个事件；先接受的先落地，后一个自动顺延/补齐。"""
    _reset()
    first = approved_leave("店长，我周六早班能请个假吗？", "EMP002")
    second = approved_leave("店长，我周六早班能请个假吗？", "EMP004")
    assert first["pending"]["employee_id"] != second["pending"]["employee_id"]
    assert first["pending"]["employee_name"] == "孙丽"
    assert second["pending"]["employee_name"] == "吴强"

    first_pending = first["pending"]
    first = agent.reply_to_candidate(first["case_id"], first_pending["option_id"], "accept")
    assert first["status"] == "RESOLVED"

    # 重新读取第二个案件：第一个事件补位后，第二个事件的兼职缺口应自动视为已覆盖
    second = _case(second["case_id"])
    assert second["status"] in {"PARTIALLY_FILLED", "NEGOTIATING"}
    assert second["pending"] is not None
    assert second["pending"]["employee_name"] == "吴强"
    assert any(g["role_label"] == "兼职伙伴" and g["status"] == "FILLED" for g in second["gaps"])

    pending = second["pending"]
    second = agent.reply_to_candidate(second["case_id"], pending["option_id"], "accept")
    assert second["status"] == "RESOLVED"
    assert all(g["status"] == "FILLED" for g in second["gaps"])


def _case(case_id: int):
    """测试辅助：读取案件详情。"""
    conn = db.connect()
    try:
        return repo.case_detail(conn, case_id)
    finally:
        conn.close()


def test_explicit_weekday_overrides_tomorrow_default():
    """消息里明确写了“周二”，不能被 LLM/默认推断成周六。"""
    _reset()
    case = agent.start_leave_event(
        "店长，我明早有课，周二早班（7点到11点）来不了了，能请个假吗？",
        "EMP002",
    )
    assert case["business_date"] == "2026-11-24"
    assert case["event_type"] == "LEAVE_REQUEST"
    # 周六的排班不应被这次周二事件改动
    conn = db.connect()
    try:
        saturday_leaves = conn.execute("""
            SELECT COUNT(*) AS c FROM leave_request
             WHERE start_at < '2026-11-28T00:00:00Z'
               AND end_at > '2026-11-28T00:00:00Z'
        """).fetchone()["c"]
        assert saturday_leaves == 0
    finally:
        conn.close()


def test_senior_leave_uses_qualified_candidate_for_both_coverage_rules(approved_leave):
    _reset()
    case = approved_leave("店长，我周六早班能请个假吗？", "EMP001")
    assert case["pending"]["employee_id"] == "EMP009"
    assert len(case["gaps"]) == 2
    case = agent.reply_to_candidate(case["case_id"], case["pending"]["option_id"], "accept")
    assert case["status"] == "RESOLVED"
    assert all(gap["status"] == "FILLED" for gap in case["gaps"])
