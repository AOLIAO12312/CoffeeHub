(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const state = { data: null, busy: false, selectedDate: null, lastCaseId: null };

  const STATUS_LABEL = {
    OPEN: "已受理", ANALYZING: "分析缺口", NEGOTIATING: "协商中",
    PARTIALLY_FILLED: "部分补位", RESOLVED: "已解决", ESCALATED: "转审批", CLOSED: "已关闭",
  };
  const STATUS_TONE = {
    OPEN: "blue", ANALYZING: "blue", NEGOTIATING: "amber",
    PARTIALLY_FILLED: "amber", RESOLVED: "green", ESCALATED: "red", CLOSED: "blue",
  };
  const GAP_TONE = { OPEN: "red", SEARCHING: "amber", NEGOTIATING: "amber", FILLED: "green", ESCALATED: "red" };
  const REASON_LABEL = {
    CLASS: "明早有课", OTHER_JOB: "另有工作", HEALTH: "身体原因",
    DISTANCE: "路程太远", FAMILY: "家庭原因", HOURS: "工时原因", UNKNOWN: "临时有事",
  };
  const DIMS = [
    ["skill_match", "技能"], ["availability", "可用"], ["hours_headroom", "余量"],
    ["cost_efficiency", "成本"], ["reliability", "稳定"], ["fairness", "公平"],
  ];

  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (m) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[m]));
  const money = (cents) => `¥${(Number(cents || 0) / 100).toFixed(2)}`;
  const hours = (minutes) => `${(Number(minutes || 0) / 60).toFixed(1)}h`;
  const pct = (n) => `${Math.round(Number(n || 0))}%`;
  const pad2 = (n) => String(n).padStart(2, "0");
  // 数据库时间戳为 UTC（YYYY-MM-DDTHH:MM:SSZ），Web UI 统一显示上海本地时间的 时:分:秒
  const timeLocal = (iso) => {
    if (!iso) return "";
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$/.exec(String(iso));
    if (!m) return String(iso).slice(11, 19);
    const d = new Date(Date.UTC(
      Number(m[1]), Number(m[2]) - 1, Number(m[3]),
      Number(m[4]), Number(m[5]), Number(m[6]),
    ) + 8 * 60 * 60 * 1000);
    return `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}:${pad2(d.getUTCSeconds())}`;
  };
  const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
  const dateLabel = (date) => {
    if (!date) return "";
    const d = new Date(`${date}T00:00:00Z`);
    return `${WEEKDAYS[d.getUTCDay()]} · ${d.getUTCMonth() + 1} 月 ${d.getUTCDate()} 日`;
  };

  let toastTimer = null;
  function toast(message, isError = false) {
    const el = $("#toast");
    el.textContent = message;
    el.classList.toggle("error", isError);
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
  }

  function setBusy(on, label = "智能体处理中…") {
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
    if (!res.ok) throw new Error(data.detail || data.message || `请求失败 ${res.status}`);
    return data;
  }

  async function refresh(caseId = null) {
    const data = await api(`/api/state${caseId ? `?case_id=${caseId}` : ""}`);
    state.data = data;
    render(data);
  }

  // -----------------------------------------------------------------------
  // 渲染
  // -----------------------------------------------------------------------
  function render(data) {
    state.data = data;
    const dates = data.week_dates || [];
    const newCase = data.latest_case;
    if (newCase && newCase.case_id !== state.lastCaseId) {
      state.lastCaseId = newCase.case_id;
      state.selectedDate = newCase.business_date;
    }
    if (!state.selectedDate || (dates.length && !dates.includes(state.selectedDate))) {
      state.selectedDate = data.business_date || dates[0] || null;
    }
    renderHeader(data);
    renderKpis(data);
    renderShifts(data);
    renderWeek(data);
    renderEmployees(data);
    renderCase(data.latest_case);
    renderRules(data.rules || []);
    renderAudit(data.audit || []);
    renderEmployeeSelect(data.employees || []);
  }

  function renderHeader(data) {
    const store = data.store || {};
    const period = data.period || {};
    $("#store-line").textContent =
      `${store.store_name || "门店"} · ${period.week_start || ""} ~ ${period.week_end || ""} · 演示周`;
    const pill = $("#llm-pill");
    const label = $("#llm-label");
    pill.classList.remove("online", "offline");
    if (data.llm?.enabled) {
      pill.classList.add("online");
      label.textContent = `DeepSeek · ${data.llm.model || "deepseek-chat"}`;
    } else {
      pill.classList.add("offline");
      label.textContent = "规则兜底模式（未配置 Key）";
    }
  }

  function renderKpis(data) {
    const cost = data.cost || {};
    const budget = data.budget || {};
    const selectedDate = state.selectedDate || data.business_date;
    const selectedShifts = (data.shifts_by_date && data.shifts_by_date[selectedDate]) || data.shifts || [];
    const gapTotal = selectedShifts.reduce((n, s) => n + Number(s.gap_count || 0), 0);
    const latestChange = data.latest_change;
    const openCases = Number(data.open_case_count || 0);
    const budgetPct = Number(budget.used_pct || 0);
    const items = [
      { label: "本周已排工时", value: hours(cost.total_minutes), sub: `${Number(cost.total_minutes || 0)} 分钟`, cls: "" },
      { label: "本周人力成本", value: money(cost.total_cost_cents), sub: `预算 ${money(budget.cents)}`, cls: budgetPct > 100 ? "warn" : "good" },
      { label: "预算使用率", value: pct(budgetPct), sub: `剩余 ${money(budget.remaining_cents)}`, cls: budgetPct > 95 ? "warn" : "", bar: budgetPct },
      { label: "当前日期缺口", value: `${gapTotal} 人`, sub: `${dateLabel(selectedDate)} · ${gapTotal ? "需要补位" : "配置达标"}`, cls: gapTotal ? "warn" : "good" },
      { label: "待处理事件", value: `${openCases}`, sub: openCases ? "有案件等待回复/审批" : "当前无待办", cls: openCases ? "warn" : "" },
      { label: "最近一次调整", value: latestChange ? (Number(latestChange.cost_delta_cents) >= 0 ? `+${money(latestChange.cost_delta_cents)}` : money(latestChange.cost_delta_cents)) : "—", sub: latestChange ? "周成本变化" : "尚无变更", cls: latestChange && latestChange.cost_delta_cents > 0 ? "warn" : "good" },
    ];
    $("#kpis").innerHTML = items.map((it) => `
      <article class="kpi ${it.cls}">
        <div class="label">${esc(it.label)}</div>
        <div class="value">${esc(it.value)}</div>
        <div class="sub">${esc(it.sub)}</div>
        ${it.bar !== undefined ? `<div class="bar"><i style="width:${Math.min(100, Math.max(2, it.bar))}%"></i></div>` : ""}
      </article>
    `).join("");
  }

  function renderShifts(data) {
    const date = state.selectedDate || data.business_date;
    const byDate = data.shifts_by_date || {};
    const shifts = byDate[date] || (date === data.business_date ? (data.shifts || []) : []);
    const title = $("#shift-board-title");
    const badge = $("#shift-date-badge");
    const hint = $("#shift-board-hint");
    if (title) title.textContent = `${dateLabel(date)}班次看板`;
    if (badge) badge.textContent = date || "";
    if (hint) {
      const gap = shifts.reduce((n, s) => n + Number(s.gap_count || 0), 0);
      const anyRequirement = shifts.some((s) => (s.requirements || []).length > 0);
      hint.textContent = !anyRequirement
        ? `当天共 ${shifts.length} 个班次；该日未配置岗位需求，当前仅展示已排班人员`
        : gap
          ? `当天共 ${shifts.length} 个班次，发现 ${gap} 个岗位缺口`
          : `当天共 ${shifts.length} 个班次；点击下方周视图可切换日期`;
    }
    const grid = $("#shift-grid");
    if (!shifts.length) {
      grid.innerHTML = `<div class="shift-empty">该日暂无排班记录</div>`;
      return;
    }
    grid.innerHTML = shifts.map((shift) => {
      const reqs = (shift.requirements || []).map((r) => {
        const gap = Number(r.gap_count || 0);
        return `<span class="req ${gap ? "gap" : ""}">${esc(r.role_label)} ${r.covered_count}/${r.min_count}${gap ? ` · 缺${gap}` : ""}</span>`;
      }).join("");
      const renderStaff = (a, from, to, slotStart, slotEnd) => {
        const cls = a.employment_type === "PART_TIME" ? "pt" : "";
        const src = a.on_leave ? "请假" : a.source === "SPLIT" ? "接力" : a.source === "REPLACEMENT" ? "顶班" : a.source === "BORROW" ? "借调" : "";
        const partial = from !== slotStart || to !== slotEnd;
        return `<span class="staff ${cls} ${a.on_leave ? "on-leave" : ""} ${src === "顶班" || src === "接力" ? "replacement" : src === "借调" ? "borrow" : ""}">
          ${esc(a.name)} <span class="empid">${esc(a.employee_id)}</span>${src ? `<span class="src">${src}</span>` : ""}${partial ? `<span class="src">${shiftClock(from)}–${shiftClock(to)}</span>` : ""}
        </span>`;
      };
      const slots = [];
      const shiftEnd = Date.parse(shift.end_at);
      const assignments = (shift.assignments || []).map((entry) => ({
        entry, from: Date.parse(entry.planned_start_at), to: Date.parse(entry.planned_end_at),
      }));
      for (let start = Date.parse(shift.start_at); start < shiftEnd; start += 3600000) {
        const end = Math.min(start + 3600000, shiftEnd);
        const shortages = (shift.gap_segments || []).filter(
          (g) => Date.parse(g.segment_start) < end && Date.parse(g.segment_end) > start
        );
        const staff = assignments.filter(({from, to}) => from < end && to > start)
          .map(({entry, from, to}) => renderStaff(entry, Math.max(from, start), Math.min(to, end), start, end))
          .join("");
        const gapLabels = shortages.map((g) => {
          const from = Math.max(start, Date.parse(g.segment_start));
          const to = Math.min(end, Date.parse(g.segment_end));
          const time = from === start && to === end ? "" : ` · ${shiftClock(from)}–${shiftClock(to)}`;
          return `<span class="req gap">${esc(g.role_label)} 缺${esc(g.gap_count)}人${time}</span>`;
        }).join("");
        slots.push(`<div class="shift-hour"><span class="time">${shiftClock(start)}–${shiftClock(end)}</span>
          <div class="staff-chips">${staff || '<span class="muted tiny">暂无排班</span>'}${gapLabels}</div></div>`);
      }
      const gap = Number(shift.gap_count || 0);
      const hasRequirements = (shift.requirements || []).length > 0;
      const statusBadge = gap
        ? `<span class="badge red">缺 ${gap} 人</span>`
        : hasRequirements
          ? `<span class="badge green">配置达标</span>`
          : `<span class="badge badge-soft">未配置需求</span>`;
      return `
        <article class="shift-card ${shift.traffic_level === "PEAK" ? "peak" : ""} ${gap ? "has-gap" : ""}">
          <div class="shift-title">
            <div><b>${esc(shift.template_name)}</b><div class="time">${esc(shift.start_local)}–${esc(shift.end_local)} · ${shift.traffic_level === "PEAK" ? "高峰" : "常规"}</div></div>
            ${statusBadge}
          </div>
          <div class="req-list">${reqs || `<span class="muted tiny">未配置岗位需求</span>`}</div>
          <div class="shift-hours">${slots.join("")}</div>
          ${gap ? `<div class="shift-gap-hint">⚠ 该班次低于最低配置，需触发补位</div>` : ""}
        </article>`;
    }).join("");
  }

  function shiftClock(timestamp) {
    return new Date(timestamp + 8 * 3600000).toISOString().slice(11, 16);
  }

  function renderWeek(data) {
    const cells = {};
    (data.week_board || []).forEach((row) => {
      cells[row.business_date] = cells[row.business_date] || {};
      cells[row.business_date][row.template_code] = Number(row.staffed || 0);
    });
    const dates = data.week_dates?.length
      ? data.week_dates
      : Object.keys(cells).sort();
    const tpls = ["MORNING", "MIDDAY", "EVENING", "CLOSE"];
    $("#week-grid").innerHTML = dates.map((date) => {
      const map = cells[date] || {};
      const dots = tpls.map((t) => `<i class="${map[t] ? "ok" : "warn"}"></i>`).join("");
      const staffed = Object.values(map).reduce((a, b) => a + b, 0);
      const selected = date === state.selectedDate ? "selected" : "";
      return `<button type="button" class="week-cell ${selected}" data-date="${date}"
                title="查看 ${dateLabel(date)} 班次">
        <div class="day">${dateLabel(date).split(" · ")[0]}</div>
        <div class="num">${staffed}</div>
        <div class="tpl">${dots}</div>
      </button>`;
    }).join("");
  }

  function renderEmployees(data) {
    const rows = (data.employees || []).map((e) => {
      const cap = Number(e.weekly_cap_minutes || 1);
      const assigned = Number(e.assigned_minutes || 0);
      const ratio = Math.min(100, assigned / cap * 100);
      const over = assigned > cap;
      const ot = Number(e.overtime_minutes || 0);
      return `<tr>
        <td><div class="emp-name">${esc(e.name)} ${Number(e.on_leave_today || 0) ? `<span class="tag leave">请假</span>` : ""}</div><div class="emp-meta">${esc(e.employee_id)}</div></td>
        <td><span class="tag ${e.employment_type === "PART_TIME" ? "pt" : ""}">${e.employment_type === "PART_TIME" ? "兼职" : "全职"}</span></td>
        <td class="emp-meta">${esc(e.skill_text || "—")}</td>
        <td class="hours-bar">
          <div class="track"><i class="${over ? "over" : ""}" style="width:${ratio}%"></i></div>
          <div class="caption"><span>${hours(assigned)}</span><span>上限 ${hours(cap)}</span></div>
        </td>
        <td>${ot ? `<span class="badge amber">加班 ${hours(ot)}</span>` : `<span class="muted">—</span>`}</td>
        <td>${money(e.estimated_cost_cents)}</td>
      </tr>`;
    }).join("");
    $("#employee-table").innerHTML = `
      <thead><tr><th>员工</th><th>类型</th><th>技能</th><th>本周工时</th><th>加班</th><th>预估成本</th></tr></thead>
      <tbody>${rows}</tbody>`;
  }

  function renderEmployeeSelect(employees) {
    const select = $("#employee-select");
    if (select.dataset.ready === "1") return;
    select.innerHTML = `<option value="">自动识别（LLM）</option>` + employees
      .map((e) => `<option value="${esc(e.employee_id)}">${esc(e.employee_id)} · ${esc(e.name)}（${e.employment_type === "PART_TIME" ? "兼职" : "全职"}）</option>`)
      .join("");
    select.value = "EMP002";
    select.dataset.ready = "1";
  }

  // -----------------------------------------------------------------------
  // 案件工作区
  // -----------------------------------------------------------------------
  function renderCase(c) {
    const workspace = $("#agent-workspace");
    const badge = $("#agent-status-badge");
    if (!c) {
      badge.textContent = "待命";
      badge.className = "badge badge-soft";
      workspace.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">🫖</div>
          <p>还没有正在处理的事件</p>
          <p class="muted">输入员工消息触发，或点击上方演示场景。</p>
        </div>`;
      return;
    }
    badge.textContent = c.leave_status === "SUBMITTED" ? "待主管审批" :
      c.leave_status === "REJECTED" ? "请假已拒绝" : STATUS_LABEL[c.status] || c.status;
    badge.className = `badge ${STATUS_TONE[c.status] || "badge-soft"}`;

    const html = [];
    html.push(renderCaseBanner(c));
    if (c.leave_status === "SUBMITTED") {
      html.push(`<div class="case-banner">
        <div class="title">待主管审批请假</div>
        <div class="reply-actions">
          <button class="btn green" data-action="leave-decision" data-decision="approve">同意请假</button>
          <button class="btn red" data-action="leave-decision" data-decision="reject">拒绝请假</button>
        </div>
      </div>`);
    } else if (c.leave_status !== "REJECTED" && !c.gaps?.length) {
      const noRequirement = String(c.summary || "").includes("尚未配置");
      html.push(`<div class="case-banner">
        <div class="title-row"><div class="title">${noRequirement ? "该班次未配置最低岗位需求" : "本次事件未产生可计算缺口"}</div><span class="badge ${noRequirement ? "amber" : "green"}">${noRequirement ? "无法评估缺口" : "无需补位"}</span></div>
        <div class="event-text">${esc(c.summary || "请假已记录；当前班次岗位配置仍达标。")}</div>
        <div class="case-badges"><span class="badge badge-soft">请假记录已保留</span><span class="badge badge-soft">审计日志已写入</span></div>
      </div>`);
    }
    if (c.gaps?.length) html.push(renderGaps(c.gaps));
    if (c.ranking_profile?.relay) html.push(renderRelay(c.ranking_profile.relay));
    if (c.pending) html.push(renderPending(c.pending, c.strategy === "SPLIT_RELAY"));
    else if (c.status === "NEGOTIATING") html.push(`<div class="muted tiny">等待候选人回复…</div>`);
    if (c.change) html.push(renderChange(c.change));
    if (c.plan) html.push(renderPlan(c.plan));
    if (c.candidates?.length) html.push(renderCandidates(c));
    if (c.run?.steps?.length) html.push(renderRun(c.run));
    workspace.innerHTML = html.join("");
  }

  function renderCaseBanner(c) {
    const payload = c.payload || {};
    const meta = payload.parse_meta || {};
    const metaText = meta.source === "llm"
      ? `LLM 解析 · ${meta.model || "deepseek"} · ${meta.latency_ms || "?"}ms`
      : meta.source === "preset" ? "场景预设 · 无需 LLM 解析" : "规则兜底解析";
    return `
      <div class="case-banner">
        <div class="title-row">
          <div class="title">案件 #${c.case_id} · ${esc(c.business_date)}</div>
          <span class="badge ${STATUS_TONE[c.status] || "badge-soft"}">${esc(c.strategy === "SPLIT_RELAY" && c.status === "PARTIALLY_FILLED" ? "接力待确认" : STATUS_LABEL[c.status] || c.status)}</span>
        </div>
        <div class="event-text">“${esc(c.event_text || "")}”</div>
        <div class="case-badges">
          <span class="badge blue">${esc(metaText)}</span>
          <span class="badge badge-soft">置信度 ${(Number(payload.confidence || 0) * 100).toFixed(0)}%</span>
          <span class="badge badge-soft">请假：${esc(c.leave_type || "—")} · ${esc(c.leave_status || "")}</span>
          ${c.summary ? `<span class="badge badge-soft">${esc(c.summary)}</span>` : ""}
        </div>
      </div>`;
  }

  function renderRun(run) {
    const steps = (run.steps || []).map((s) => {
      const type = String(s.step_type || "").toLowerCase();
      const name = s.tool_name || s.step_type;
      const out = s.output || {};
      let summary = "";
      if (s.tool_name === "parse_leave_event") {
        const p = out.parsed || {};
        summary = `${p.employee_id || "?"} · ${p.business_date || "?"} · ${p.start_local || ""}-${p.end_local || ""} · ${out.meta?.source || ""}`;
      } else if (s.tool_name === "analyze_gap") {
        summary = `缺口 ${(out.gaps || []).length} 个：` + (out.gaps || []).map((g) => `${g.role}缺${g.missing}`).join("，");
      } else if (s.tool_name === "rank_candidates") {
        summary = `落库候选 ${out.options ?? "?"} 条，合规候选 ${out.eligible ?? "?"} 人`;
        if (out.optimized_plans !== undefined) summary += `，求解方案 ${out.optimized_plans} 个`;
      } else if (s.tool_name === "notify_candidate") {
        summary = `${out.employee_id || ""} 通知已发送（第 ${out.negotiation_id || "?"} 轮）`;
      } else if (s.tool_name === "record_reply") {
        summary = `回复 ${out.reply || ""}${out.reason ? `（${REASON_LABEL[out.reason] || out.reason}）` : ""}`;
      } else if (s.tool_name === "apply_schedule_change") {
        summary = `变更单 #${out.change_id || "?"} 已落库`;
      } else if (s.tool_name === "create_emergency_plan") {
        summary = `应急预案 #${out.plan_id || "?"}，审批 #${out.approval_id || "?"}`;
      } else if (s.tool_name === "escalate") {
        summary = "升级审批";
      } else if (s.tool_name === "narrate_change" || s.tool_name === "narrate_extreme") {
        summary = out.text || "LLM 文本说明已写入变更单";
      } else {
        summary = JSON.stringify(out).slice(0, 120);
      }
      return `<div class="step ${type}">
        <div class="step-dot"></div>
        <div>
          <div class="step-tool">${esc(name)}</div>
          <div class="step-meta">${esc(s.status || "")} · ${s.latency_ms ? `${s.latency_ms}ms` : "工具层"} · ${esc(timeLocal(s.created_at))}</div>
          <div class="step-output">${esc(summary)}</div>
        </div>
      </div>`;
    }).join("");
    return `
      <div class="case-section">
        <div class="section-title"><h3>智能体运行轨迹</h3><span class="muted">${esc(run.model || "")} · ${esc(run.status || "")}</span></div>
        <div class="timeline">${steps}</div>
      </div>`;
  }

  function renderGaps(gaps) {
    const rows = gaps.map((g) => {
      const filled = g.status === "FILLED";
      return `<div class="gap-row ${filled ? "filled" : ""}">
        <span>${esc(g.role_label)} · ${esc(g.start_local)}–${esc(g.end_local)}</span>
        <b>${filled ? "已补齐" : `缺 ${g.gap_count} 人 / ${g.gap_minutes}人分钟`}</b>
      </div>`;
    }).join("");
    return `<div class="case-section"><div class="section-title"><h3>覆盖缺口</h3><span class="muted">${gaps.length} 条岗位需求</span></div><div class="gap-list">${rows}</div></div>`;
  }

  function renderCandidates(caseData) {
    const openGapIds = new Set((caseData.gaps || [])
      .filter((g) => g.status !== "FILLED")
      .map((g) => String(g.gap_id)));
    if (!openGapIds.size) return "";
    const byGap = {};
    (caseData.candidates || []).forEach((o) => {
      if (!openGapIds.has(String(o.gap_id))) return;
      byGap[o.gap_id] = byGap[o.gap_id] || [];
      byGap[o.gap_id].push(o);
    });
    const blocks = Object.entries(byGap).map(([gapId, options]) => {
      const gap = (caseData.gaps || []).find((g) => String(g.gap_id) === String(gapId));
      const eligible = options.filter((o) =>
        o.eligibility === "ELIGIBLE" && !o.score_detail?.relay && ["RANKED", "NOTIFIED", "ACCEPTED", "SELECTED"].includes(o.status)
      );
      const blocked = options.filter((o) => o.eligibility !== "ELIGIBLE");
      const cards = eligible.map((o) => renderCandidate(o, gap)).join("")
        || `<div class="muted tiny">当前无新增可用候选</div>`;
      const blockedHtml = blocked.length ? `
        <details class="blocked-box">
          <summary>查看 ${blocked.length} 名被合规拦截的候选（为什么没用 TA）</summary>
          <div class="blocked-reasons">
            ${blocked.map((o) => `<div class="blocked-reason"><b>${esc(o.name)}</b>（${esc(o.employee_id)}）· ${esc(o.blocked_rule_code || "")}<br>${esc(o.block_reason || "")}</div>`).join("")}
          </div>
        </details>` : "";
      return `${gap ? `<div class="muted tiny" style="margin-top:6px">缺口：${esc(gap.role_label)} × ${gap.gap_count}</div>` : ""}
        <div class="candidate-list">${cards}</div>${blockedHtml}`;
    }).join("");
    return `<div class="case-section"><div class="section-title"><h3>替班方案与合规证据</h3><span class="muted">按方案顺位联系候补</span></div>${blocks}</div>`;
  }

  function renderRelay(relay) {
    const plans = (relay.plans || []).map((plan, index) => `
      <div class="candidate eligible">
        <div class="cand-name">${index === 0 ? "当前接力方案" : `备选方案 ${index + 1}`}</div>
        <div class="cand-sub">${plan.status === "OPTIMAL" ? "已证最优" : "已找到可行方案"} · 补位成本 ${money(plan.cost_cents)}</div>
        ${plan.segments.map((s) => `<div class="cand-reason">${esc(s.start_local)}–${esc(s.end_local)} · ${esc(s.name)}（${esc(s.employee_id)}）</div>`).join("")}
      </div>`).join("");
    const gaps = (relay.uncovered || []).map(([start, end]) => `${esc(start)}–${esc(end)}`).join("、");
    const reason = {
      UNKNOWN: "求解时限内未找到完整接力方案",
      SOLVER_ERROR: "求解器暂不可用，待店长协调",
      UNSUPPORTED_WINDOW: "时段未达到小时粒度或最短连续工时要求",
    }[relay.status] || "当前规则下无完整接力方案";
    return `<div class="case-section"><div class="section-title"><h3>小时接力</h3>
      <span class="muted">${relay.slot_minutes} 分钟一格 · 连续至少 ${relay.minimum_hours} 小时</span></div>
      <div class="candidate-list">${plans || `<div class="muted tiny">${gaps ? `无人覆盖 ${gaps}` : reason}</div>`}</div></div>`;
  }

  function renderCandidate(o, gap) {
    const scores = o.score_detail?.scores || {};
    const solver = o.score_detail?.solver;
    const estimate = typeof solver?.net_cost_delta_cents === "number"
      ? ` · 预计净变化 ${money(solver.net_cost_delta_cents)}` : "";
    const method = solver ? (solver.method === "cp_sat" ? " · CP-SAT" : " · 规则排序") : "";
    const bars = DIMS.map(([key, label]) => {
      const value = Number(scores[key] || 0);
      return `<div class="score-bar">${label}<div class="track"><i style="width:${Math.min(100, value / 25 * 100)}%"></i></div></div>`;
    }).join("");
    return `<div class="candidate ${o.eligibility === "ELIGIBLE" ? "eligible" : "blocked"}">
      <div class="cand-top">
        <div><span class="cand-name">${esc(o.name)}</span> <span class="cand-sub">${esc(o.employee_id)} · ${o.employment_type === "PART_TIME" ? "兼职" : "全职"} · 第 ${o.rank_no} 顺位${method}</span></div>
        <span class="cand-score">${Number(o.total_score || 0).toFixed(1)}</span>
      </div>
      <div class="cand-reason">${esc(o.reason_text || "")}</div>
      <div class="cand-reason">边际成本 ${money(o.cost_estimate_cents)}${estimate}${o.coverage_minutes ? ` · 覆盖 ${o.coverage_minutes}min` : ""}</div>
      <div class="score-bars">${bars}</div>
    </div>`;
  }

  function renderPending(p, split) {
    const reasons = Object.entries(REASON_LABEL)
      .map(([k, v]) => `<option value="${k}">${v}</option>`).join("");
    return `
      <div class="pending-card">
        <div class="pending-top">
          <div><div class="pending-name">${esc(p.employee_name || p.employee_id)}</div>
          <div class="muted tiny">${split ? "接力成员" : `候补顺位 #${p.rank_no}`} · 等待回复</div></div>
          <span class="badge amber">已发送通知</span>
        </div>
        <div class="pending-text">“${esc(p.request_text || "")}”</div>
        <div class="reply-row">
          <button class="btn green" data-action="reply" data-option="${p.option_id}" data-reply="accept">✓ 模拟：同意顶班</button>
          <button class="btn red" data-action="reply" data-option="${p.option_id}" data-reply="decline">✕ 模拟：拒绝</button>
          <select class="select reason-select" id="decline-reason">
            ${reasons}
          </select>
        </div>
      </div>`;
  }

  function renderChange(change) {
    const delta = Number(change.cost_delta_cents || 0);
    const items = (change.items || []).map((i) => {
      const d = Number(i.cost_delta_cents || 0);
      return `<div class="change-item">
        <span><b>${i.action}</b> ${esc(i.employee_name)} · ${Number(i.minutes_delta || 0) > 0 ? "+" : ""}${i.minutes_delta}min</span>
        <span class="${d >= 0 ? "pos" : "neg"}">${d >= 0 ? "+" : ""}${money(d)}</span>
      </div>`;
    }).join("");
    const story = change.basis?.llm_narrative;
    const candidate = change.basis?.candidate;
    return `
      <div class="change-card">
        <div class="change-head">
          <div><div class="change-title">《排班变更单》#${change.change_id}</div>
          <div class="change-sub">${esc(change.title)} · ${esc(change.business_date)} · ${esc(change.status)}</div></div>
          <span class="badge green">已落库</span>
        </div>
        <div class="money-compare">
          <div class="money-box"><div class="label">调整前周成本</div><div class="num">${money(change.cost_before_cents)}</div></div>
          <div class="delta ${delta < 0 ? "down" : ""}">${delta >= 0 ? "+" : ""}${money(delta)}</div>
          <div class="money-box after"><div class="label">调整后周成本</div><div class="num">${money(change.cost_after_cents)}</div></div>
        </div>
        <div class="change-items">${items}</div>
        ${candidate ? `<div class="candidate" style="margin-top:8px;border-left:3px solid var(--accent);padding:7px 8px"><div class="cand-sub">采用候选 · 第 ${candidate.rank_no} 顺位 ${esc(candidate.employee_id)} · 综合分 ${Number(candidate.score || 0).toFixed(2)}</div></div>` : ""}
        ${story ? `<div class="llm-story">${candidate ? "依据：" : "变更说明："}${esc(story)}</div>` : (change.reason_text ? `<div class="llm-story">${esc(change.reason_text)}</div>` : "")}
      </div>`;
  }

  function renderPlan(plan) {
    const approval = plan.approval || {};
    const pending = approval.status === "PENDING";
    const actions = plan.actions || {};
    const rows = [];
    (actions.borrow_employees || []).forEach((id) => rows.push(`跨店借调：${id}（从福田中心店支援）`));
    (actions.local_backfill || []).forEach((x) => rows.push(`本地补位：${x.employee_id}（缺口 #${x.gap_id}）`));
    (actions.menu_simplify || []).forEach((x) => rows.push(`供应降级：${x}`));
    if (actions.manual_review && actions.note) rows.push(actions.note);
    if (!rows.length) rows.push(JSON.stringify(actions));
    const shortage = (plan.shortage || []).map((s) => `${s.role_label} 缺 ${s.missing} 人`).join("，");
    return `
      <div class="plan-card">
        <div class="change-head">
          <div><div class="plan-title">⚠ 应急预案 #${plan.plan_id}</div>
          <div class="change-sub">${esc(plan.plan_type)} · 严重度 ${esc(plan.severity)} · 预估成本 ${money(plan.cost_estimate_cents)}</div></div>
          <span class="badge ${pending ? "amber" : plan.status === "EXECUTED" ? "green" : "red"}">${esc(plan.status)}</span>
        </div>
        <div class="llm-story"><b>缺口：</b>${esc(shortage || "—")}<br><b>风险说明：</b>${esc(plan.risk_text || "")}${actions.cost_note ? `<br><b>成本口径：</b>${esc(actions.cost_note)}（预估 ${money(plan.cost_estimate_cents)}，其中补贴 ${money((plan.loans || []).reduce((n, l) => n + Number(l.transport_subsidy_cents || 0), 0)) }）` : ""}</div>
        <div class="plan-actions">${rows.map((r) => `<div class="plan-action">${esc(r)}</div>`).join("")}</div>
        ${pending ? `
          <div class="muted tiny">店长审批：${esc(approval.approver_role || "STORE_MANAGER")} · PENDING</div>
          <div class="approval-row">
            <button class="btn green" data-action="approve" data-approval="${approval.approval_id}">${(plan.loans || []).length ? "✓ 批准并执行" : "✓ 确认人工处理"}</button>
            <button class="btn ghost" data-action="reject" data-approval="${approval.approval_id}">✕ 驳回</button>
          </div>` : `<div class="muted tiny">审批状态：${esc(approval.status || plan.status)} ${approval.decision_comment ? `· ${esc(approval.decision_comment)}` : ""}</div>`}
      </div>`;
  }

  function renderRules(rules) {
    $("#rules").innerHTML = rules.map((r) => `
      <div class="rule-item">
        <div class="rule-code">${esc(r.rule_code)}</div>
        <div><b>${esc(r.rule_name)}</b> <span class="badge ${r.severity === "HARD" ? "red" : r.severity === "SOFT" ? "amber" : "blue"}">${esc(r.severity)}</span>
        <div class="rule-statement">${esc(r.statement)}</div></div>
      </div>`).join("");
  }

  function renderAudit(items) {
    $("#audit").innerHTML = items.map((a) => `
      <div class="audit-item">
        <div class="audit-time">${esc(timeLocal(a.created_at))}</div>
        <div><div class="audit-action">${esc(a.action)} <span class="muted tiny">${esc(a.entity_type)} ${esc(a.entity_id)}</span></div>
        <div class="audit-detail">${esc(summarizeAudit(a))}</div></div>
      </div>`).join("");
  }

  function summarizeAudit(a) {
    const after = a.after || {};
    if (after.employee_id) return `员工 ${after.employee_id}${after.case_id ? ` · 案件 ${after.case_id}` : ""}`;
    if (after.status) return `状态 → ${after.status}`;
    if (after.cost_delta_cents !== undefined) return `成本变化 ${after.cost_delta_cents} 分`;
    if (after.reason) return after.reason;
    return JSON.stringify(after).slice(0, 100);
  }

  // -----------------------------------------------------------------------
  // 动作
  // -----------------------------------------------------------------------
  async function triggerEvent() {
    const text = $("#event-text").value.trim();
    const employee = $("#employee-select").value || null;
    if (!text) { toast("请先输入员工消息", true); return; }
    setBusy(true, "DeepSeek 正在解析事件…");
    try {
      const res = await api("/api/events", "POST", { text, employee_id: employee });
      state.data = res.state;
      state.selectedDate = res.case.business_date;
      render(res.state);
      const { start_local, end_local } = res.case.payload;
      toast(`已提交 ${res.case.business_date} ${start_local}–${end_local} 请假申请，等待主管审批`);
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
      await refresh().catch(() => {});
    }
  }

  async function reply(optionId, replyValue) {
    const c = state.data?.latest_case;
    if (!c) return;
    const reason = $("#decline-reason")?.value || "UNKNOWN";
    setBusy(true, "记录候补回复…");
    try {
      const res = await api(`/api/cases/${c.case_id}/reply`, "POST", {
        option_id: Number(optionId),
        reply: replyValue,
        reason_code: replyValue === "decline" ? reason : null,
        reason_text: replyValue === "decline" ? (REASON_LABEL[reason] || "临时有事") : null,
      });
      state.data = res.state;
      render(res.state);
      if (res.case?.change) toast("排班已更新，变更单已生成");
      else if (res.case?.status === "ESCALATED") toast("已转店长协调");
      else toast(replyValue === "accept" ? "已记录同意，等待其他接力成员" : "已记录拒绝并更新候补方案");
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
      await refresh().catch(() => {});
    }
  }

  async function decideLeave(decision) {
    const caseId = state.data?.latest_case?.case_id;
    if (!caseId) return;
    setBusy(true, "记录请假审批…");
    try {
      const res = await api(`/api/cases/${caseId}/leave/decide`, "POST", { decision });
      state.data = res.state;
      render(res.state);
      toast(decision === "approve" ? "主管已同意请假" : "主管已拒绝请假");
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
    }
  }

  async function decide(approvalId, decision) {
    setBusy(true, "记录审批结果…");
    try {
      const res = await api(`/api/approvals/${approvalId}/decide`, "POST", {
        decision,
        comment: decision === "approve" ? "同意预案，优先保障早高峰" : "请重新评估方案",
      });
      state.data = res.state;
      render(res.state);
      toast(decision === "reject" ? "已驳回预案" :
        res.case?.plan?.status === "EXECUTED" ? "预案已批准并执行" : "已记录审批，等待人工协调");
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
      await refresh().catch(() => {});
    }
  }

  async function runPreset(preset) {
    if (preset === "emp010") {
      if (!confirm("该演示会重置数据库，并模拟 EMP010 郑爽周六中午请假（午间收银缺口），继续吗？")) return;
      setBusy(true, "重置并触发 EMP010 中午请假…");
      try {
        await api("/api/reset", "POST", {});
        $("#employee-select").value = "EMP010";
        $("#event-text").value = "店长，我周六中午能请个假吗？";
        const res = await api("/api/events", "POST", {
          text: "店长，我周六中午能请个假吗？",
          employee_id: "EMP010",
        });
        state.data = res.state;
        render(res.state);
        toast("午间请假已提交，请先审批");
        document.querySelector("#agent-workspace")?.scrollIntoView({ behavior: "smooth", block: "start" });
      } catch (err) {
        toast(err.message, true);
      } finally {
        setBusy(false);
        await refresh().catch(() => {});
      }
      return;
    }
    if (preset === "scenario2") {
      if (!confirm("该演示会重置数据库并触发 EMP002 请假，用于展示 EMP003 的合规红线拦截，继续吗？")) return;
      setBusy(true, "重置并触发 EMP002 请假…");
      try {
        await api("/api/reset", "POST", {});
        $("#employee-select").value = "EMP002";
        $("#event-text").value = "店长，我明早有课，周六早班（7点到11点）来不了了，能请个假吗？";
        const res = await api("/api/events", "POST", {
          text: $("#event-text").value,
          employee_id: "EMP002",
        });
        state.data = res.state;
        render(res.state);
        toast("请假已提交，同意后可查看候选人的合规校验");
        document.querySelector("#agent-workspace")?.scrollIntoView({ behavior: "smooth", block: "start" });
      } catch (err) {
        toast(err.message, true);
      } finally {
        setBusy(false);
        await refresh().catch(() => {});
      }
      return;
    }
    if (!confirm("该演示会重置数据库到初始排班，继续吗？")) return;
    const demos = {
      scenario1: ["/api/demo/scenario1", "首选拒绝 → 顺延", "场景一完成：EMP008 拒绝，EMP009 接受"],
      scenario3: ["/api/demo/extreme", "极端缺人转审批", "已生成跨店借调预案，等待店长审批"],
      relay: ["/api/demo/relay", "小时接力补位", "已生成接力方案，请逐一确认成员"],
    };
    const [path, description, done] = demos[preset];
    setBusy(true, `运行演示：${description}…`);
    try {
      await api("/api/reset", "POST", {});
      const res = await api(path, "POST", {});
      state.data = res.state;
      render(res.state);
      toast(done);
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
      await refresh().catch(() => {});
    }
  }

  // -----------------------------------------------------------------------
  // 事件绑定
  // -----------------------------------------------------------------------
  document.addEventListener("click", (event) => {
    const dateBtn = event.target.closest("[data-date]");
    if (dateBtn) {
      state.selectedDate = dateBtn.dataset.date;
      if (state.data) {
        renderShifts(state.data);
        renderWeek(state.data);
      }
      return;
    }
    const btn = event.target.closest("[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    if (action === "leave-decision") decideLeave(btn.dataset.decision);
    if (action === "reply") reply(btn.dataset.option, btn.dataset.reply);
    if (action === "approve") decide(btn.dataset.approval, "approve");
    if (action === "reject") decide(btn.dataset.approval, "reject");
  });

  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => runPreset(btn.dataset.preset));
  });

  $("#btn-trigger").addEventListener("click", triggerEvent);
  $("#btn-reset").addEventListener("click", async () => {
    if (!confirm("重置数据库到初始演示排班？")) return;
    setBusy(true, "重置演示数据…");
    try {
      const data = await api("/api/reset", "POST", {});
      state.data = data;
      render(data);
      toast("已重置为初始排班");
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
    }
  });
  $("#btn-check-llm").addEventListener("click", async () => {
    setBusy(true, "测试 DeepSeek 连接…");
    try {
      const res = await api("/api/llm/check", "POST", {});
      if (res.online) {
        $("#llm-pill").classList.add("online");
        toast(`DeepSeek 在线：${res.ping?.meta?.latency_ms || "?"}ms · ${res.ping?.text || "OK"}`);
      } else {
        toast(`LLM 不可用：${res.error || "未配置 Key"}`, true);
      }
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(false);
    }
  });

  refresh().catch((err) => toast(err.message, true));
})();
