(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const state = {
    events: [],
    filter: "all",
    selectedEventId: null,
    selectedCaseId: null,
    detail: null,
    busy: false,
  };

  const CASE_LABEL = {
    OPEN: "已受理", ANALYZING: "分析缺口", NEGOTIATING: "协商中",
    PARTIALLY_FILLED: "部分补位", RESOLVED: "已解决", ESCALATED: "转审批", CLOSED: "已关闭",
  };
  const CASE_TONE = {
    OPEN: "blue", ANALYZING: "blue", NEGOTIATING: "amber",
    PARTIALLY_FILLED: "amber", RESOLVED: "green", ESCALATED: "red", CLOSED: "blue",
  };
  const REASON_LABEL = {
    CLASS: "明早有课", OTHER_JOB: "另有工作", HEALTH: "身体原因",
    DISTANCE: "路程太远", FAMILY: "家庭原因", HOURS: "工时原因", UNKNOWN: "临时有事",
  };
  const EVENT_TYPE = {
    LEAVE_REQUEST: "请假", NO_SHOW: "缺勤", SHIFT_SWAP: "换班",
    DEMAND_CHANGE: "需求变更", MANUAL: "手动事件",
  };
  const LEAVE_TYPE = { SICK: "病假", PERSONAL: "事假", EMERGENCY: "紧急", ANNUAL: "年假", OTHER: "其他" };

  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (m) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[m]));
  const money = (cents) => `¥${(Number(cents || 0) / 100).toFixed(2)}`;
  const pad2 = (n) => String(n).padStart(2, "0");
  const timeLocal = (iso) => {
    if (!iso) return "";
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$/.exec(String(iso));
    if (!m) return String(iso).slice(11, 19);
    const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) + 8 * 3600 * 1000);
    return `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}:${pad2(d.getUTCSeconds())}`;
  };
  const dateLocal = (iso) => {
    if (!iso) return "";
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$/.exec(String(iso));
    if (!m) return String(iso).slice(0, 10);
    const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) + 8 * 3600 * 1000);
    return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())} ${timeLocal(iso)}`;
  };
  const weekday = (date) => ["周日", "周一", "周二", "周三", "周四", "周五", "周六"][new Date(`${date}T00:00:00Z`).getUTCDay()];

  let toastTimer = null;
  function toast(msg, isError = false) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.toggle("error", isError);
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
  }

  function setBusy(on, label = "处理中…") {
    state.busy = on;
    document.querySelectorAll("button").forEach((b) => { b.disabled = on; });
    let overlay = document.querySelector(".loading-overlay");
    if (on) {
      if (!overlay) {
        overlay = document.createElement("div");
        overlay.className = "loading-overlay";
        overlay.innerHTML = `<div class="loading-card"><span class="spinner"></span>${esc(label)}</div>`;
        document.body.appendChild(overlay);
      }
    } else if (overlay) {
      overlay.remove();
    }
  }

  async function api(path, method = "GET", body = null) {
    const options = { method, headers: { "Content-Type": "application/json" } };
    if (body) options.body = JSON.stringify(body);
    const res = await fetch(path, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `请求失败 ${res.status}`);
    return data;
  }

  function needsApproval(ev) {
    return ev.leave_status === "SUBMITTED" || ev.plan?.approval_status === "PENDING";
  }

  function statusOf(ev) {
    if (ev.leave_status === "SUBMITTED") return { text: "待主管审批请假", tone: "amber" };
    if (ev.leave_status === "REJECTED") return { text: "请假已拒绝", tone: "badge-soft" };
    const approvalStatus = ev.plan?.approval_status || ev.plan?.approval?.status;
    if (approvalStatus === "PENDING") return { text: "待店长审批", tone: "red" };
    if (ev.pending) return { text: "待员工回复", tone: "amber" };
    if (ev.case_status === "RESOLVED") return { text: ev.change ? "已处理" : "已记录", tone: "green" };
    if (ev.case_status === "CLOSED") return { text: "已关闭", tone: "badge-soft" };
    if (ev.case_status === "ESCALATED") return { text: "转审批", tone: "red" };
    return { text: CASE_LABEL[ev.case_status] || ev.case_status || "处理中", tone: CASE_TONE[ev.case_status] || "blue" };
  }

  async function load(keepSelection = true) {
    const data = await api("/api/events");
    state.events = data.events || [];
    if (!state.events.length) {
      state.selectedEventId = null;
      state.selectedCaseId = null;
      state.detail = null;
      renderAll();
      return;
    }
    if (!keepSelection || !state.events.some((e) => e.event_id === state.selectedEventId)) {
      state.selectedEventId = state.events[0].event_id;
    }
    const selected = state.events.find((e) => e.event_id === state.selectedEventId);
    state.selectedCaseId = selected?.case_id || null;
    if (state.selectedCaseId) {
      state.detail = await api(`/api/cases/${state.selectedCaseId}`);
    } else {
      state.detail = null;
    }
    renderAll();
  }

  async function selectEvent(eventId) {
    state.selectedEventId = eventId;
    const ev = state.events.find((e) => e.event_id === eventId);
    state.selectedCaseId = ev?.case_id || null;
    if (state.selectedCaseId) {
      try {
        state.detail = await api(`/api/cases/${state.selectedCaseId}`);
      } catch (err) {
        state.detail = null;
        toast(err.message, true);
      }
    } else {
      state.detail = null;
    }
    renderList();
    renderDetail();
    history.replaceState(null, "", `#event-${eventId}`);
  }

  function renderAll() {
    renderKpis();
    renderList();
    renderDetail();
  }

  function renderKpis() {
    const total = state.events.length;
    const reply = state.events.filter((e) => e.pending).length;
    const approval = state.events.filter(needsApproval).length;
    const done = state.events.filter((e) => ["RESOLVED", "CLOSED"].includes(e.case_status)).length;
    $("#kpis").innerHTML = [
      { label: "全部事件", value: total, sub: "请假 / 缺勤 / 换班" },
      { label: "待员工回复", value: reply, sub: reply ? "候选协商等待中" : "无待回复" },
      { label: "待店长审批", value: approval, sub: approval ? "应急预案待审批" : "无待审批" },
      { label: "已处理 / 关闭", value: done, sub: "有完整审计与变更记录" },
    ].map((x) => `<article class="kpi ${x.label.includes("待") && x.value ? "warn" : ""}">
      <div class="label">${esc(x.label)}</div>
      <div class="value">${esc(x.value)}</div>
      <div class="sub">${esc(x.sub)}</div>
    </article>`).join("");
    $("#list-count").textContent = `${total} 个事件`;
  }

  function filteredEvents() {
    if (state.filter === "reply") return state.events.filter((e) => e.pending);
    if (state.filter === "approval") return state.events.filter(needsApproval);
    if (state.filter === "done") return state.events.filter((e) => ["RESOLVED", "CLOSED"].includes(e.case_status));
    return state.events;
  }

  function renderList() {
    const list = filteredEvents();
    const box = $("#event-list");
    if (!list.length) {
      box.innerHTML = `<div class="event-list-empty">当前筛选条件下没有事件</div>`;
      return;
    }
    box.innerHTML = list.map((ev) => {
      const status = statusOf(ev);
      const selected = ev.event_id === state.selectedEventId ? "selected" : "";
      const type = EVENT_TYPE[ev.event_type] || ev.event_type;
      const leave = LEAVE_TYPE[ev.leave_type] || ev.leave_type || "";
      const tags = [];
      if (Number(ev.gap_open || 0) > 0) tags.push(`<span class="mini-tag gap">缺口 ${ev.gap_open}</span>`);
      else if (Number(ev.gap_total || 0) > 0) tags.push(`<span class="mini-tag ok">缺口已补齐</span>`);
      else tags.push(`<span class="mini-tag">无缺口</span>`);
      if (ev.pending) tags.push(`<span class="mini-tag">等待 ${esc(ev.pending.employee_name)}</span>`);
      if (ev.change) tags.push(`<span class="mini-tag">变更 #${ev.change.change_id}</span>`);
      if (ev.plan) tags.push(`<span class="mini-tag">预案 #${ev.plan.plan_id}</span>`);
      return `<button type="button" class="event-item ${selected}" data-event="${ev.event_id}">
        <div class="event-item-top">
          <div class="event-person">
            <div class="avatar ${ev.employment_type === "PART_TIME" ? "pt" : ""}">${esc((ev.employee_name || "?").slice(0, 1))}</div>
            <div class="who">
              <div class="name">${esc(ev.employee_name || "未知员工")} <span class="muted tiny">${type}${leave ? ` · ${leave}` : ""}</span></div>
              <div class="meta">${esc(ev.employee_id || "")} · ${esc(ev.business_date || dateLocal(ev.occurred_at).slice(0, 10))} ${esc(weekday(ev.business_date || dateLocal(ev.occurred_at).slice(0, 10)))}</div>
            </div>
          </div>
          <div class="event-when">${esc(dateLocal(ev.occurred_at))}</div>
        </div>
        <div class="event-item-message">${esc(ev.raw_text || "")}</div>
        <div class="event-item-bottom">
          <div class="event-item-tags">${tags.join("")}</div>
          <span class="badge ${status.tone === "badge-soft" ? "badge-soft" : status.tone}">${esc(status.text)}</span>
        </div>
        <div class="event-item-id">事件 #${ev.event_id}${ev.case_id ? ` · 案件 #${ev.case_id}` : ""}</div>
      </button>`;
    }).join("");
  }

  function renderDetail() {
    const box = $("#event-detail");
    const detail = state.detail;
    if (!detail) {
      box.innerHTML = `<div class="empty-state"><div class="empty-icon">📭</div><p>该事件暂无案件详情</p><p class="muted">可能只记录了事件，尚未进入补位流程。</p></div>`;
      return;
    }
    const ev = state.events.find((e) => e.event_id === state.selectedEventId) || {};
    const status = statusOf({ ...ev, ...detail, pending: detail.pending, plan: detail.plan });
    const payload = detail.payload || {};
    const meta = payload.parse_meta || {};
    const metaText = meta.source === "llm"
      ? `LLM 解析 · ${meta.model || "deepseek"} · ${meta.latency_ms || "?"}ms`
      : meta.source === "preset" ? "场景预设" : "规则兜底解析";

    const html = [];
    html.push(`<div class="detail-head">
      <div>
        <div class="detail-title">${esc(EVENT_TYPE[detail.event_type] || "请假")}事件 #${detail.event_id}</div>
        <div class="detail-sub">案件 #${detail.case_id} · ${esc(detail.business_date)} ${esc(weekday(detail.business_date))} · ${esc(CASE_LABEL[detail.status] || detail.status)}</div>
      </div>
      <span class="badge ${status.tone === "badge-soft" ? "badge-soft" : status.tone}">${esc(status.text)}</span>
    </div>`);

    html.push(`<div class="detail-employee">
      <div class="avatar ${ev.employment_type === "PART_TIME" ? "pt" : ""}">${esc((ev.employee_name || "?").slice(0, 1))}</div>
      <div><div class="name">${esc(ev.employee_name || ev.employee_id || "员工")}</div>
      <div class="meta">${esc(ev.employee_id || "")} · ${ev.employment_type === "PART_TIME" ? "兼职" : "全职"} · 请假类型：${esc(LEAVE_TYPE[detail.leave_type] || detail.leave_type || "—")}</div></div>
    </div>`);

    html.push(`<div class="detail-message">${esc(detail.event_text || "")}</div>`);
    html.push(`<div class="detail-meta">
      <span class="badge blue">${esc(metaText)}</span>
      <span class="badge badge-soft">置信度 ${(Number(payload.confidence || 0) * 100).toFixed(0)}%</span>
      <span class="badge badge-soft">渠道 ${esc(detail.channel || "WEB")}</span>
      <span class="badge ${detail.leave_status === "APPROVED" ? "green" : "amber"}">请假 ${esc(detail.leave_status || "")}</span>
      <span class="badge badge-soft">事件时间 ${esc(timeLocal(detail.event_time || ev.occurred_at))}</span>
      <span class="badge badge-soft">correlation ${esc(detail.correlation_id || "")}</span>
    </div>`);

    if (detail.gaps?.length) {
      html.push(`<div class="detail-section"><div class="detail-section-head"><h3>覆盖缺口</h3><span class="muted">${detail.gaps.length} 条岗位需求</span></div>`);
      detail.gaps.forEach((g) => {
        const filled = g.status === "FILLED";
        html.push(`<div class="detail-gap ${filled ? "filled" : ""}">
          <span>${esc(g.role_label)} · ${esc(g.start_local)}-${esc(g.end_local)}</span>
          <b>${filled ? "已补齐" : `缺 ${g.gap_count} 人 · ${g.gap_minutes} 人分钟`}</b>
        </div>`);
      });
      html.push(`</div>`);
    } else if (detail.leave_status === "SUBMITTED") {
      html.push(`<div class="detail-section">
        <div class="detail-section-head"><h3>主管审批请假</h3><span class="muted">${esc(payload.start_local || "")}–${esc(payload.end_local || "")}</span></div>
        <div class="reply-actions">
          <button class="btn green" data-action="leave-decision" data-decision="approve">同意请假</button>
          <button class="btn red" data-action="leave-decision" data-decision="reject">拒绝请假</button>
        </div>
      </div>`);
    } else if (detail.leave_status === "REJECTED") {
      html.push(`<div class="detail-section"><div class="no-action-box">主管已拒绝请假</div></div>`);
    } else {
      html.push(`<div class="detail-section"><div class="no-action-box">该事件未产生可计算缺口：${esc(detail.summary || "请假已记录，岗位配置仍达标")}</div></div>`);
    }

    if (detail.pending) html.push(renderPending(detail));
    if (detail.change) html.push(renderChange(detail.change));
    if (detail.plan) html.push(renderPlan(detail.plan));
    if (detail.candidates?.length) html.push(renderCandidates(detail));
    if (detail.run?.steps?.length) html.push(renderRun(detail.run));

    html.push(`<div class="detail-actions-bar">
      <span class="hint">所有操作都会写入审计日志与智能体轨迹</span>
      <a class="btn ghost" href="/">去指挥台触发新事件</a>
    </div>`);
    box.innerHTML = html.join("");
  }

  function renderPending(detail) {
    const p = detail.pending;
    const reasons = Object.entries(REASON_LABEL).map(([k, v]) => `<option value="${k}">${v}</option>`).join("");
    return `<div class="detail-section">
      <div class="detail-section-head"><h3>待员工回复</h3><span class="muted">顺位 #${p.rank_no} · 已发送通知</span></div>
      <div class="detail-pending">
        <div class="line"><div class="who">${esc(p.employee_name || p.employee_id)}</div><span class="badge amber">等待回复</span></div>
        <div class="event-item-message" style="margin-top:6px">${esc(p.request_text || "")}</div>
        <div class="reply-actions">
          <button class="btn green" data-action="reply" data-option="${p.option_id}" data-reply="accept">✓ 模拟：同意顶班</button>
          <button class="btn red" data-action="reply" data-option="${p.option_id}" data-reply="decline">✕ 模拟：拒绝</button>
          <select class="select" id="decline-reason">${reasons}</select>
        </div>
      </div>
    </div>`;
  }

  function renderChange(change) {
    const delta = Number(change.cost_delta_cents || 0);
    const items = (change.items || []).map((i) => {
      const d = Number(i.cost_delta_cents || 0);
      return `<div class="change-line"><span><b>${esc(i.action)}</b> ${esc(i.employee_name)} · ${Number(i.minutes_delta || 0) > 0 ? "+" : ""}${i.minutes_delta}min</span>
        <span class="${d >= 0 ? "pos" : "neg"}">${d >= 0 ? "+" : ""}${money(d)}</span></div>`;
    }).join("");
    const story = change.basis?.llm_narrative;
    return `<div class="detail-section">
      <div class="detail-section-head"><h3>排班变更单 #${change.change_id}</h3><span class="badge green">${esc(change.status)}</span></div>
      <div class="detail-change">
        <div class="detail-sub">${esc(change.title)} · ${esc(change.business_date)}</div>
        <div class="change-money">
          <div class="box"><div class="k">调整前周成本</div><div class="v">${money(change.cost_before_cents)}</div></div>
          <div class="delta">${delta >= 0 ? "+" : ""}${money(delta)}</div>
          <div class="box"><div class="k">调整后周成本</div><div class="v">${money(change.cost_after_cents)}</div></div>
        </div>
        <div class="change-list">${items}</div>
        ${story ? `<div class="llm-story">${esc(story)}</div>` : ""}
      </div>
    </div>`;
  }

  function renderPlan(plan) {
    const approval = plan.approval || {};
    const pending = approval.status === "PENDING";
    const actions = plan.actions || {};
    const rows = [];
    (actions.borrow_employees || []).forEach((id) => rows.push(`跨店借调：${id}`));
    (actions.local_backfill || []).forEach((x) => rows.push(`本地补位：${x.employee_id}`));
    (actions.menu_simplify || []).forEach((x) => rows.push(`供应降级：${x}`));
    if (!rows.length) rows.push(JSON.stringify(actions));
    return `<div class="detail-section">
      <div class="detail-section-head"><h3>应急预案 #${plan.plan_id}</h3><span class="badge ${pending ? "red" : plan.status === "EXECUTED" ? "green" : "badge-soft"}">${esc(plan.status)}</span></div>
      <div class="detail-plan">
        <div class="detail-sub">${esc(plan.plan_type)} · 严重度 ${esc(plan.severity)} · 预估成本 ${money(plan.cost_estimate_cents)}</div>
        <div class="llm-story"><b>风险说明：</b>${esc(plan.risk_text || "")}</div>
        <div class="plan-actions-list">${rows.map((r) => `<div class="row">${esc(r)}</div>`).join("")}</div>
        ${pending ? `<div class="approval-buttons">
          <button class="btn green" data-action="approve" data-approval="${approval.approval_id}">✓ 批准并执行</button>
          <button class="btn ghost" data-action="reject" data-approval="${approval.approval_id}">✕ 驳回</button>
        </div>` : `<div class="detail-sub">审批状态：${esc(approval.status || plan.status)}${approval.decision_comment ? ` · ${esc(approval.decision_comment)}` : ""}</div>`}
      </div>
    </div>`;
  }

  function renderCandidates(detail) {
    const openGapIds = new Set((detail.gaps || [])
      .filter((g) => g.status !== "FILLED")
      .map((g) => String(g.gap_id)));
    if (!openGapIds.size) return "";
    const groups = {};
    detail.candidates.forEach((o) => {
      if (!openGapIds.has(String(o.gap_id))) return;
      groups[o.gap_id] = groups[o.gap_id] || [];
      groups[o.gap_id].push(o);
    });
    let html = `<div class="detail-section"><div class="detail-section-head"><h3>候补排序与合规证据</h3><span class="muted">仅前 3 个当前可用候选展开</span></div>`;
    Object.entries(groups).forEach(([gapId, options]) => {
      const gap = detail.gaps.find((g) => String(g.gap_id) === String(gapId));
      const eligible = options.filter((o) =>
        o.eligibility === "ELIGIBLE" && ["RANKED", "NOTIFIED", "ACCEPTED", "SELECTED"].includes(o.status)
      ).slice(0, 3);
      const blocked = options.filter((o) => o.eligibility !== "ELIGIBLE");
      html += `<div class="detail-sub" style="margin:4px 0">缺口：${esc(gap?.role_label || gapId)} × ${gap?.gap_count || "?"}</div>`;
      if (!eligible.length) {
        html += `<div class="no-action-box" style="margin-bottom:6px">当前没有新的可用候选；等待其他补位或审批结果。</div>`;
      }
      eligible.forEach((o) => {
        html += `<div class="candidate eligible" style="margin-bottom:5px">
          <div class="cand-top"><span class="cand-name">${esc(o.employee_id)} · ${esc(o.name)}</span><span class="cand-score">${Number(o.total_score || 0).toFixed(1)}</span></div>
          <div class="cand-sub">第 ${o.rank_no} 顺位 · 状态 ${esc(o.status)} · 边际成本 ${money(o.cost_estimate_cents)} · ${esc(o.reason_text || "")}</div>
        </div>`;
      });
      if (blocked.length) {
        html += `<details class="blocked-box"><summary>查看 ${blocked.length} 名被合规拦截的候选</summary><div class="blocked-reasons">`;
        blocked.forEach((o) => {
          html += `<div class="blocked-reason"><b>${esc(o.name)}</b>（${esc(o.employee_id)}）· ${esc(o.blocked_rule_code || "")}<br>${esc(o.block_reason || "")}</div>`;
        });
        html += `</div></details>`;
      }
    });
    html += `</div>`;
    return html;
  }

  function renderRun(run) {
    const steps = run.steps.slice(-8).map((s) => {
      const type = String(s.step_type || "").toLowerCase();
      const summary = s.tool_name === "parse_leave_event"
        ? "解析请假消息"
        : s.tool_name === "analyze_gap"
          ? "扫描排班缺口"
          : s.tool_name === "rank_candidates"
            ? "候选排序与合规校验"
            : s.tool_name === "notify_candidate"
              ? "发送候选通知"
              : s.tool_name === "record_reply"
                ? "记录员工回复"
                : s.tool_name === "apply_schedule_change"
                  ? "变更排班"
                  : s.tool_name === "create_emergency_plan"
                    ? "生成应急预案"
                    : s.tool_name || s.step_type;
      return `<div class="step ${type}"><div class="step-dot"></div><div>
        <div class="step-tool">${esc(summary)}</div>
        <div class="step-meta">${esc(s.status || "")} · ${esc(timeLocal(s.created_at))}</div>
      </div></div>`;
    }).join("");
    return `<div class="detail-section"><div class="detail-section-head"><h3>智能体轨迹</h3><span class="muted">${esc(run.model || "")} · ${esc(run.status || "")}</span></div><div class="detail-run timeline">${steps}</div></div>`;
  }

  async function reply(optionId, replyValue) {
    const caseId = state.detail?.case_id;
    if (!caseId) return;
    const reason = $("#decline-reason")?.value || "UNKNOWN";
    setBusy(true, replyValue === "accept" ? "记录同意并更新排班…" : "记录拒绝并顺延…");
    try {
      await api(`/api/cases/${caseId}/reply`, "POST", {
        option_id: Number(optionId),
        reply: replyValue,
        reason_code: replyValue === "decline" ? reason : null,
        reason_text: replyValue === "decline" ? (REASON_LABEL[reason] || "临时有事") : null,
      });
      toast(replyValue === "accept" ? "已记录同意，排班与变更单已更新" : "已记录拒绝，系统自动顺延");
      await load(true);
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
    }
  }

  async function decide(approvalId, decision) {
    setBusy(true, decision === "approve" ? "执行应急预案…" : "记录审批结果…");
    try {
      await api(`/api/approvals/${approvalId}/decide`, "POST", {
        decision,
        comment: decision === "approve" ? "同意预案，优先保障高峰" : "请重新评估",
      });
      toast(decision === "approve" ? "预案已批准并执行" : "已驳回预案");
      await load(true);
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
    }
  }

  async function decideLeave(decision) {
    const caseId = state.detail?.case_id;
    if (!caseId) return;
    setBusy(true, "记录请假审批…");
    try {
      await api(`/api/cases/${caseId}/leave/decide`, "POST", { decision });
      await load(true);
      toast(decision === "approve" ? "主管已同意请假" : "主管已拒绝请假");
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
    }
  }

  // events
  document.addEventListener("click", (event) => {
    const item = event.target.closest("[data-event]");
    if (item) { selectEvent(Number(item.dataset.event)); return; }
    const btn = event.target.closest("[data-action]");
    if (!btn) return;
    if (btn.dataset.action === "leave-decision") decideLeave(btn.dataset.decision);
    if (btn.dataset.action === "reply") reply(btn.dataset.option, btn.dataset.reply);
    if (btn.dataset.action === "approve") decide(btn.dataset.approval, "approve");
    if (btn.dataset.action === "reject") decide(btn.dataset.approval, "reject");
  });

  document.querySelectorAll(".event-filter").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.filter = btn.dataset.filter;
      document.querySelectorAll(".event-filter").forEach((b) => b.classList.toggle("active", b === btn));
      renderList();
    });
  });
  $("#btn-refresh").addEventListener("click", () => load(true).catch((err) => toast(err.message, true)));

  // 从 URL hash 恢复选中事件
  const hash = /^#event-(\d+)$/.exec(location.hash);
  if (hash) {
    state.selectedEventId = Number(hash[1]);
  }
  load(!!state.selectedEventId).catch((err) => toast(err.message, true));
})();
