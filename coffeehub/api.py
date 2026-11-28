"""FastAPI 入口：Web UI + JSON API。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.requests import Request

from . import agent, config, db, repo
from .llm import LLMError, llm

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

app = FastAPI(title="CoffeeHub 动态排班智能体", version="1.0")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.on_event("startup")
def _startup() -> None:
    db.init_db(reset=False)


def _state(case_id: int | None = None) -> dict[str, Any]:
    conn = db.connect()
    try:
        data = repo.dashboard(conn)
        if case_id:
            detail = repo.case_detail(conn, case_id)
            if detail:
                data["latest_case"] = detail
                data["latest_case_id"] = case_id
        data["llm"] = llm.status()
        return data
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {"request": request})


@app.get("/schedule", response_class=HTMLResponse)
def schedule_page(request: Request):
    return templates.TemplateResponse(request, "schedule.html", {"request": request})


@app.get("/events", response_class=HTMLResponse)
def events_page(request: Request):
    return templates.TemplateResponse(request, "events.html", {"request": request})


@app.get("/api/state")
def api_state(case_id: int | None = None):
    return _state(case_id)


@app.get("/api/events")
def api_events():
    conn = db.connect()
    try:
        return {"events": repo.events_overview(conn), "llm": llm.status()}
    finally:
        conn.close()


@app.get("/api/cases/{case_id}")
def api_case(case_id: int):
    conn = db.connect()
    try:
        detail = repo.case_detail(conn, case_id)
        if not detail:
            raise HTTPException(404, "案件不存在")
        return detail
    finally:
        conn.close()


class EventIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    employee_id: str | None = None


@app.post("/api/events")
def api_event(body: EventIn):
    try:
        case = agent.start_leave_event(body.text.strip(), body.employee_id)
    except agent.AgentError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"case": case, "state": _state(case["case_id"])}


class ReplyIn(BaseModel):
    option_id: int
    reply: str
    reason_code: str | None = None
    reason_text: str | None = None


@app.post("/api/cases/{case_id}/reply")
def api_reply(case_id: int, body: ReplyIn):
    try:
        case = agent.reply_to_candidate(case_id, body.option_id, body.reply,
                                        body.reason_code, body.reason_text)
    except agent.AgentError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"case": case, "state": _state(case_id)}


@app.post("/api/demo/scenario1")
def api_demo_scenario1():
    try:
        case = agent.auto_scenario1()
    except agent.AgentError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"case": case, "state": _state(case.get("case_id"))}


@app.post("/api/demo/extreme")
def api_demo_extreme():
    try:
        case = agent.start_extreme_scenario()
    except agent.AgentError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"case": case, "state": _state(case.get("case_id"))}


@app.post("/api/demo/relay")
def api_demo_relay():
    try:
        case = agent.start_relay_demo()
    except agent.AgentError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"case": case, "state": _state(case.get("case_id"))}


class ApprovalIn(BaseModel):
    decision: str
    comment: str | None = None


@app.post("/api/cases/{case_id}/leave/decide")
def api_decide_leave(case_id: int, body: ApprovalIn):
    try:
        case = agent.decide_leave(case_id, body.decision, body.comment)
    except agent.AgentError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"case": case, "state": _state(case_id)}


@app.post("/api/approvals/{approval_id}/decide")
def api_decide(approval_id: int, body: ApprovalIn):
    try:
        case = agent.decide_approval(approval_id, body.decision, body.comment)
    except agent.AgentError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"case": case, "state": _state(case.get("case_id"))}


@app.post("/api/reset")
def api_reset():
    db.init_db(reset=True)
    return _state()


@app.get("/api/llm/status")
def api_llm_status():
    return llm.status()


@app.post("/api/llm/check")
def api_llm_check():
    try:
        return {**llm.status(), "online": True, "ping": llm.ping()}
    except LLMError as exc:
        return {**llm.status(), "online": False, "error": str(exc)}
