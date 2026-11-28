"""Candidate enumeration, API integration, and safe confirmation."""
from contextlib import closing
from datetime import date
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from coffeehub import agent, config, db
from coffeehub.api import app
from coffeehub.llm import llm
from coffeehub.solver import (
    Employee, Interval, LinearBound, MinimumCoverage, SolveRequest, StorePolicy, solve_agent_alternatives,
)
from coffeehub.solver_adapter import rank_single_gap


@pytest.fixture
def seeded(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "integration.db")
    monkeypatch.setattr(llm, "enabled", False)
    db.init_db(reset=True)


def _two_hour_request():
    window = Interval(8, 10)
    return SolveRequest(
        "test", date(2026, 11, 28), (window,),
        tuple(Employee(name, frozenset(), False, (window,), rate, rate, 40, 44, 8)
              for name, rate in (("A", 1000), ("B", 2000))),
        (),
        (LinearBound({"metric": "assignment_sum"}, "==", 2),),
        policy=StorePolicy("test", (window,), (MinimumCoverage(window, 1),)),
    )


def test_alternatives_exhaust_each_distinct_team_or_each_distinct_schedule():
    request = _two_hour_request()
    teams = solve_agent_alternatives(request, {}, max_plans=5)
    assert teams.stop_reason == "EXHAUSTED"
    plans = (teams.primary, *teams.alternatives)
    assert [plan.status for plan in plans] == ["OPTIMAL"] * 3
    assert [set(shift.employee_id for shift in item.plan.shifts) for item in plans] == [
        {"A"}, {"B"}, {"A", "B"},
    ]
    assert [item.plan.wage_delta_cents for item in plans] == [2000, 4000, 3000]

    assignments = solve_agent_alternatives(request, {}, max_plans=5, distinct_by="assignments")
    assert assignments.stop_reason == "EXHAUSTED"
    assert len({item.plan.shifts for item in (assignments.primary, *assignments.alternatives)}) == 4


def test_multiple_plans_keep_real_infeasibility_and_unknown_statuses():
    problem = _two_hour_request()
    proposed = {"hard_constraints": [
        {"type": "linear_bound", "id": "impossible", "expression": {"metric": "assignment_sum"},
         "operator": "==", "value": 0},
    ]}
    outcome = solve_agent_alternatives(problem, proposed)
    assert outcome.stop_reason == "INFEASIBLE"
    assert any(rule.rule_id == "impossible" for rule in outcome.primary.infeasibility.conflicting_rules)
    assert outcome.alternatives == ()
    with patch("coffeehub.solver.monotonic", side_effect=(0, 6)):
        timeout = solve_agent_alternatives(problem, {})
    assert (timeout.primary.status, timeout.stop_reason, timeout.alternatives) == ("UNKNOWN", "TIME_LIMIT", ())


def test_adapter_compares_four_whole_shift_replacements_in_proven_order():
    eligible = [
        {"employee_id": name, "total_score": score, "cost_estimate_cents": cost, "score_detail": {},
         "store_id": "test", "business_date": "2026-11-28", "employment_type": "PART_TIME",
         "window_minutes": 240}
        for name, score, cost in (("B", 80, 1700), ("C", 82, 1700), ("A", 82, 1700), ("D", 80, 900))
    ]
    ranked = rank_single_gap(eligible)
    assert [row["employee_id"] for row in ranked] == ["A", "C", "D", "B"]
    assert all(row["score_detail"]["solver"]["method"] == "cp_sat" for row in ranked)
    assert ranked[0]["score_detail"]["solver"]["objective_values"] == [-8200, 1700, 0]


def test_framework_api_returns_plans_and_confirms_the_matching_estimate(seeded):
    with TestClient(app) as client:
        response = client.post("/api/events", json={"text": "店长，我周六早班能请个假吗？", "employee_id": "EMP002"})
        assert response.status_code == 200, response.text
        case = response.json()["case"]
        assert case["leave_status"] == "SUBMITTED"
        assert not case["gaps"] and not case["candidates"] and not case["pending"]
        assert not case["change"]
        response = client.post(f"/api/cases/{case['case_id']}/leave/decide", json={"decision": "approve"})
        assert response.status_code == 200, response.text
        case = response.json()["case"]
        assert case["leave_status"] == "APPROVED"
        eligible = [option for option in case["candidates"] if option["eligibility"] == "ELIGIBLE"]
        assert [option["employee_id"] for option in eligible] == ["EMP008", "EMP009"]
        assert {option["score_detail"]["solver"]["method"] for option in eligible} == {"cp_sat"}
        assert all(option["coverage_minutes"] == 240 for option in eligible)
        step = next(item for item in case["run"]["steps"] if item["tool_name"] == "rank_candidates")
        assert step["output"]["optimized_plans"] == 2

        endpoint = f"/api/cases/{case['case_id']}/reply"
        declined = client.post(endpoint, json={"option_id": eligible[0]["option_id"], "reply": "decline"})
        assert declined.status_code == 200, declined.text
        assert declined.json()["case"]["pending"]["employee_id"] == "EMP009"
        accepted = client.post(endpoint, json={"option_id": eligible[1]["option_id"], "reply": "accept"})
        assert accepted.status_code == 200, accepted.text
        final = accepted.json()["case"]
        assert final["status"] == "RESOLVED"
        assert final["change"]["cost_delta_cents"] == eligible[1]["score_detail"]["solver"]["net_cost_delta_cents"]


def test_confirmation_rechecks_live_candidate_eligibility(seeded, approved_leave):
    case = approved_leave("店长，我周六早班能请个假吗？", "EMP002")
    with closing(db.connect()) as conn:
        conn.execute("UPDATE employee SET status = 'RESIGNED' WHERE employee_id = 'EMP008'")
    updated = agent.reply_to_candidate(case["case_id"], case["pending"]["option_id"], "accept")
    assert updated["pending"]["employee_id"] == "EMP009"
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM schedule_change").fetchone()[0] == 0


def test_multiple_missing_people_go_to_manual_coordination(seeded, approved_leave):
    with closing(db.connect()) as conn:
        conn.execute("""
            UPDATE shift_requirement SET min_count = min_count + 1
             WHERE role_label = '咖啡师' AND shift_id IN (
                 SELECT shift_id FROM shift WHERE business_date = ? AND template_code = 'MORNING'
             )
        """, (config.DEMO_BUSINESS_DATE,))
    case = approved_leave("店长，我周六早班能请个假吗？", "EMP002")
    assert case["status"] == "ESCALATED"
    assert case["pending"] is None
    assert any(gap["gap_count"] > 1 for gap in case["gaps"])
    approved = agent.decide_approval(case["plan"]["approval"]["approval_id"], "approve")
    assert approved["status"] == "ESCALATED"
    assert approved["plan"]["status"] == "APPROVED"
    assert approved["change"] is None
