from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from coffeehub import agent, config, db, relay
from coffeehub.api import app
from coffeehub.llm import llm


@pytest.fixture
def seeded(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "relay.db")
    monkeypatch.setattr(llm, "enabled", False)
    db.init_db(reset=True)


@pytest.mark.parametrize("minimum", (1, 2))
def test_relay_waits_for_all_confirmations_before_writing(seeded, monkeypatch, minimum):
    monkeypatch.setattr(config, "MIN_REPLACEMENT_HOURS", minimum)
    with TestClient(app) as client:
        response = client.post("/api/demo/relay")
        assert response.status_code == 200, response.text
        case = response.json()["case"]
        plan = case["ranking_profile"]["relay"]
        assert case["strategy"] == "SPLIT_RELAY"
        assert plan["slot_minutes"] == 60 and plan["minimum_hours"] == minimum
        assert len(plan["plans"]) == 3
        segments = plan["plans"][0]["segments"]
        assert [(item["start_local"], item["end_local"]) for item in segments] == [
            ("07:00", "09:00"), ("09:00", "11:00"),
        ]
        endpoint = f"/api/cases/{case['case_id']}/reply"
        response = client.post(endpoint, json={"option_id": case["pending"]["option_id"], "reply": "accept"})
        assert response.status_code == 200, response.text
        case = response.json()["case"]
        assert case["status"] == "PARTIALLY_FILLED"
        assert case["change"] is None
        with closing(db.connect()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM assignment WHERE source = 'SPLIT'").fetchone()[0] == 0

        response = client.post(endpoint, json={"option_id": case["pending"]["option_id"], "reply": "accept"})
        assert response.status_code == 200, response.text
        case = response.json()["case"]
        change = case["change"]
        assert case["status"] == "RESOLVED" and change["change_type"] == "SPLIT_RELAY"
        assert len(change["items"]) == 3
        assert change["minutes_delta"] == 0
        assert change["cost_delta_cents"] == sum(item["cost_delta_cents"] for item in change["items"])
        assert case["gaps"][0]["status"] == "FILLED"
        with closing(db.connect()) as conn:
            rows = conn.execute("SELECT planned_minutes FROM assignment WHERE source = 'SPLIT'").fetchall()
            assert [row["planned_minutes"] for row in rows] == [120, 120]
            deficit = conn.execute("""
                SELECT MAX(gap_count) FROM v_shift_requirement_coverage WHERE shift_id = ?
            """, (case["gaps"][0]["shift_id"],)).fetchone()[0]
            assert deficit == 0


@pytest.mark.parametrize("minimum", (1, 2))
def test_one_hour_segment_is_feasible_only_with_the_one_hour_minimum(seeded, monkeypatch, minimum, approved_leave):
    monkeypatch.setattr(config, "MIN_REPLACEMENT_HOURS", minimum)
    with closing(db.connect()) as conn:
        conn.executemany("""
            INSERT INTO availability
                (employee_id, specific_date, start_time, end_time, availability_type)
            VALUES (?, ?, ?, ?, 'UNAVAILABLE')
        """, [
            ("EMP008", config.DEMO_BUSINESS_DATE, "08:00", "11:00"),
            ("EMP009", config.DEMO_BUSINESS_DATE, "07:00", "08:00"),
            ("EMP003", config.DEMO_BUSINESS_DATE, "07:00", "11:00"),
        ])
    case = approved_leave("店长，我周六早班能请个假吗？", "EMP002")
    plan = case["ranking_profile"]["relay"]
    if minimum == 2:
        assert case["status"] == "ESCALATED"
        assert case["pending"] is None
        assert plan["status"] == "INFEASIBLE"
    else:
        assert case["strategy"] == "SPLIT_RELAY"
        assert [item["minutes"] for item in plan["plans"][0]["segments"]] == [60, 180]


def test_replanning_after_decline_preserves_the_accepted_segment(seeded, monkeypatch):
    monkeypatch.setattr(config, "MIN_REPLACEMENT_HOURS", 2)
    case = agent.start_relay_demo()
    first_id = case["pending"]["option_id"]
    case = agent.reply_to_candidate(case["case_id"], first_id, "accept")
    assert case["pending"]["employee_id"] == "EMP003"
    case = agent.reply_to_candidate(case["case_id"], case["pending"]["option_id"], "decline")
    assert case["pending"]["employee_id"] == "EMP009"
    approved = case["ranking_profile"]["relay"]["plans"][0]["segments"][0]
    assert (approved["option_id"], approved["start_local"], approved["end_local"]) == (first_id, "07:00", "09:00")
    assert case["change"] is None
    accepted = [item["employee_id"] for item in case["negotiations"] if item["status"] == "ACCEPTED"]
    assert accepted == ["EMP008"]
    case = agent.reply_to_candidate(case["case_id"], case["pending"]["option_id"], "accept")
    assert case["status"] == "RESOLVED"
    assert {item["employee_id"] for item in case["change"]["items"] if item["action"] == "ADD"} == {
        "EMP008", "EMP009",
    }


def test_coverage_counts_people_at_the_same_time_and_preserves_existing_db(seeded):
    with closing(db.connect()) as conn:
        count = conn.execute("SELECT COUNT(*) FROM assignment").fetchone()[0]
        conn.execute("PRAGMA user_version = 0")
    db.init_db(reset=False)
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM assignment").fetchone()[0] == count
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2

    case = agent.start_relay_demo()
    gap = case["gaps"][0]
    segment = case["ranking_profile"]["relay"]["plans"][0]["segments"][0]
    with closing(db.connect()) as conn:
        conn.execute("""
            INSERT INTO assignment
                (shift_id, employee_id, planned_start_at, planned_end_at, planned_minutes,
                 hourly_rate_cents_snapshot, employment_type_snapshot, status, source)
            SELECT ?, employee_id, ?, ?, ?, hourly_rate_cents, employment_type, 'CONFIRMED', 'SPLIT'
              FROM employee WHERE employee_id = ?
        """, (gap["shift_id"], segment["start_at"], segment["end_at"], segment["minutes"],
              segment["employee_id"]))
        cover = conn.execute("SELECT gap_count FROM v_shift_requirement_coverage WHERE requirement_id = ?",
                             (gap["requirement_id"],)).fetchone()[0]
        assert cover == 1


def test_hour_grid_preserves_the_actual_start_time_and_rejects_short_remainders(monkeypatch):
    monkeypatch.setattr(config, "MIN_REPLACEMENT_HOURS", 1)
    assert relay.hourly_slots("2026-11-28T04:30:00Z", "2026-11-28T06:30:00Z") == (
        ("2026-11-28T04:30:00Z", "2026-11-28T05:30:00Z"),
        ("2026-11-28T05:30:00Z", "2026-11-28T06:30:00Z"),
    )
    assert not relay.applicable("2026-11-28T04:00:00Z", "2026-11-28T05:30:00Z")


@pytest.mark.parametrize("model_returns_full_shift", (False, True))
def test_early_departure_only_replaces_the_final_hour(seeded, monkeypatch, model_returns_full_shift):
    monkeypatch.setattr(config, "MIN_REPLACEMENT_HOURS", 1)
    if model_returns_full_shift:
        monkeypatch.setattr(llm, "parse_leave", lambda *args: {
            "data": {"employee_id": "EMP003", "template_code": "MIDDAY",
                     "start_local": "07:00", "end_local": "11:00"},
            "meta": {},
        })
    message = "店长，我明早有课，周六早班得早点走，能请个假吗？我10点左右想离开去11.多我约了医生"
    with TestClient(app) as client:
        response = client.post("/api/events", json={"text": message, "employee_id": "EMP002"})
        assert response.status_code == 200, response.text
        case_id = response.json()["case"]["case_id"]
        response = client.post(f"/api/cases/{case_id}/leave/decide", json={"decision": "approve"})
        assert response.status_code == 200, response.text
    body = response.json()
    case = body["case"]
    gap = case["gaps"][0]
    assert len(case["gaps"]) == 1
    assert (gap["start_local"], gap["end_local"]) == ("10:00", "11:00")
    assert gap["gap_minutes"] == 60
    assert case["pending"]["coverage_minutes"] == 60
    shift = next(s for s in body["state"]["shifts"] if s["shift_id"] == gap["shift_id"])
    assert [(s["segment_start"], s["segment_end"]) for s in shift["gap_segments"]] == [
        (gap["window_start_at"], gap["window_end_at"]),
    ]
    with closing(db.connect()) as conn:
        rows = conn.execute("""
            SELECT strftime('%H:%M', segment_start, '+8 hours'),
                   strftime('%H:%M', segment_end, '+8 hours'), on_leave
              FROM v_assignment_presence
             WHERE shift_id = ? AND employee_id = 'EMP002'
             ORDER BY segment_start
        """, (gap["shift_id"],)).fetchall()
        assert [tuple(row) for row in rows] == [("07:00", "10:00", 0), ("10:00", "11:00", 1)]

    case = agent.reply_to_candidate(case["case_id"], case["pending"]["option_id"], "accept")
    assert case["status"] == "RESOLVED"
    assert case["gaps"][0]["status"] == "FILLED"
    assert case["change"]["minutes_delta"] == 0
    assert {item["action"]: item["minutes_delta"] for item in case["change"]["items"]} == {
        "ADJUST": -60, "ADD": 60,
    }
    with closing(db.connect()) as conn:
        minutes = conn.execute("""
            SELECT planned_minutes FROM assignment
             WHERE shift_id = ? AND employee_id = 'EMP002' AND status = 'CONFIRMED'
        """, (gap["shift_id"],)).fetchall()
        assert [row[0] for row in minutes] == [180]


def test_early_departure_without_a_time_requires_clarification(seeded):
    with pytest.raises(agent.AgentError, match="确认几点离开"):
        agent.start_leave_event("店长，我周六早班想早点走，能请假吗？", "EMP002")
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM leave_request").fetchone()[0] == 0


@pytest.mark.parametrize("model_reverses_interval", (False, True))
def test_wednesday_late_arrival_only_marks_absence_before_arrival(seeded, monkeypatch, model_reverses_interval):
    if model_reverses_interval:
        def parse_leave(text, context, hint):
            assert context["business_date"] == "2026-11-25"
            assert {shift["business_date"] for shift in context["shifts"]} == {"2026-11-25"}
            return {"data": {"employee_id": "EMP004", "business_date": "2026-11-28",
                             "template_code": "MORNING", "start_local": "09:00",
                             "end_local": "11:00"}, "meta": {}}

        monkeypatch.setattr(llm, "parse_leave", parse_leave)
    with TestClient(app) as client:
        response = client.post("/api/events", json={
            "text": "张伟：店长，我不太舒服，周三上午9点多到",
        })
        assert response.status_code == 200, response.text
        case_id = response.json()["case"]["case_id"]
        response = client.post(f"/api/cases/{case_id}/leave/decide", json={"decision": "approve"})
        assert response.status_code == 200, response.text
    body = response.json()
    case = body["case"]
    assert case["business_date"] == "2026-11-25"
    assert case["payload"]["employee_id"] == "EMP004"
    assert (case["payload"]["start_local"], case["payload"]["end_local"]) == ("07:00", "09:00")
    assert all(gap["end_local"] <= "09:00" for gap in case["gaps"])
    days = body["state"]["shifts_by_date"]
    wednesday = next(s for s in days["2026-11-25"] if s["template_code"] == "MORNING")
    segments = [(a["start_local"], a["end_local"], a["on_leave"])
                for a in wednesday["assignments"] if a["employee_id"] == "EMP004"]
    assert segments == [("07:00", "09:00", 1), ("09:00", "11:00", 0)]
    saturday = next(s for s in days["2026-11-28"] if s["template_code"] == "MORNING")
    assert any(a["employee_id"] == "EMP002" and not a["on_leave"] for a in saturday["assignments"])


def test_late_arrival_without_a_time_requires_clarification(seeded):
    with pytest.raises(agent.AgentError, match="确认几点到岗"):
        agent.start_leave_event("张伟：周三上午我会晚点到", None)


def test_rejected_leave_preserves_the_roster(seeded):
    with TestClient(app) as client:
        response = client.post("/api/events", json={"text": "李雷周六早班请假"})
        assert response.status_code == 200, response.text
        body = response.json()
        case_id = body["case"]["case_id"]
        initial_shifts = body["state"]["shifts"]
        assert all(not a["on_leave"] for shift in initial_shifts for a in shift["assignments"])
        endpoint = f"/api/cases/{case_id}/leave/decide"
        response = client.post(endpoint, json={"decision": "reject"})
        assert response.status_code == 200, response.text
        body = response.json()
        case = body["case"]
        assert (case["leave_status"], case["status"]) == ("REJECTED", "CLOSED")
        assert not case["gaps"] and not case["pending"] and not case["change"]
        assert body["state"]["shifts"] == initial_shifts
        assert client.post(endpoint, json={"decision": "approve"}).status_code == 400
