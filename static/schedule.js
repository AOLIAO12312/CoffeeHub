(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const state = { data: null, view: "shift" };
  const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
  const TPL_ORDER = ["MORNING", "MIDDAY", "EVENING", "CLOSE"];
  const TPL_SHORT = { MORNING: "早", MIDDAY: "午", EVENING: "晚", CLOSE: "闭" };
  const TPL_CLASS = { MORNING: "morning", MIDDAY: "midday", EVENING: "evening", CLOSE: "close" };

  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (m) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[m]));
  const money = (cents) => `¥${(Number(cents || 0) / 100).toFixed(2)}`;
  const hours = (minutes) => `${(Number(minutes || 0) / 60).toFixed(1)}h`;
  const dateLabel = (date) => {
    if (!date) return "";
    const d = new Date(`${date}T00:00:00Z`);
    return `${WEEKDAYS[d.getUTCDay()]} · ${d.getUTCMonth() + 1}/${d.getUTCDate()}`;
  };

  let toastTimer = null;
  function toast(msg, isError = false) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.toggle("error", isError);
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 3000);
  }

  async function load() {
    const res = await fetch("/api/state");
    if (!res.ok) throw new Error(`加载失败 ${res.status}`);
    state.data = await res.json();
    render();
  }

  function render() {
    const data = state.data;
    const store = data.store || {};
    const period = data.period || {};
    $("#store-line").textContent = `${store.store_name || ""} · ${period.week_start || ""} ~ ${period.week_end || ""}`;

    const allShifts = Object.values(data.shifts_by_date || {}).flat();
    const weekGap = allShifts.reduce((n, s) => n + Number(s.gap_count || 0), 0);
    const employeeCount = (data.employees || []).length;
    const items = [
      { label: "本周已排工时", value: hours(data.cost?.total_minutes), sub: `${Number(data.cost?.total_minutes || 0)} 分钟` },
      { label: "本周人力成本", value: money(data.cost?.total_cost_cents), sub: `预算使用 ${Number(data.budget?.used_pct || 0).toFixed(1)}%` },
      { label: "本周班次 / 员工", value: `${allShifts.length} / ${employeeCount}`, sub: "周一至周六 · 4 个班次模板" },
      { label: "整周覆盖缺口", value: `${weekGap} 人`, sub: weekGap ? "存在低于最低配置的班次" : "所有班次满足最低配置" },
    ];
    $("#kpis").innerHTML = items.map((it) => `
      <article class="kpi ${it.label.includes("缺口") && weekGap ? "warn" : ""}">
        <div class="label">${esc(it.label)}</div>
        <div class="value">${esc(it.value)}</div>
        <div class="sub">${esc(it.sub)}</div>
      </article>`).join("");

    if (state.view === "employee") {
      $("#view-title").textContent = "员工视角 · 每个人这一周怎么排";
      $("#view-subtitle").textContent = "横向查看每位员工在周一至周六的班次、工时与请假情况";
      renderEmployeeView(data);
      $("#shift-view").hidden = true;
      $("#employee-view").hidden = false;
    } else {
      $("#view-title").textContent = "班次视角 · 整周排班";
      $("#view-subtitle").textContent = "横向查看每天各时段的排班与岗位覆盖率";
      renderShiftView(data);
      $("#shift-view").hidden = false;
      $("#employee-view").hidden = true;
    }
  }

  function employeeMeta(data) {
    const map = {};
    (data.employees || []).forEach((e) => { map[e.employee_id] = e; });
    return map;
  }

  function chip(assignment) {
    const typeClass = assignment.employment_type === "PART_TIME" ? "pt" : "";
    const source = assignment.source;
    const sourceClass = ["REPLACEMENT", "SPLIT"].includes(source) ? "replacement" : source === "BORROW" ? "borrow" : "";
    const leaveClass = assignment.on_leave ? "on-leave" : "";
    const tag = assignment.on_leave
      ? `<span class="tag-mini lev">请假</span>`
      : source === "REPLACEMENT"
        ? `<span class="tag-mini rep">顶班</span>`
        : source === "BORROW"
          ? `<span class="tag-mini bor">借调</span>`
          : "";
    return `<span class="emp-chip ${typeClass} ${sourceClass} ${leaveClass}" title="${esc(assignment.employee_id)} · ${esc(assignment.start_local)}-${esc(assignment.end_local)}">
      <span class="who">${esc(assignment.name)}</span>${tag}
    </span>`;
  }

  function renderShiftView(data) {
    const dates = data.week_dates || Object.keys(data.shifts_by_date || {}).sort();
    const byDate = data.shifts_by_date || {};
    const dayStaff = {};
    dates.forEach((date) => {
      const shifts = byDate[date] || [];
      dayStaff[date] = shifts.reduce((n, s) => n + (s.assignments || []).filter((a) => !a.on_leave).length, 0);
    });
    const today = data.business_date;

    let html = `<div class="matrix-wrap"><table class="week-matrix"><thead><tr><th class="matrix-corner">班次</th>`;
    dates.forEach((date) => {
      html += `<th class="matrix-day ${date === today ? "today" : ""}">
        <div class="wd">${WEEKDAYS[new Date(`${date}T00:00:00Z`).getUTCDay()]}</div>
        <div class="dt">${date.slice(5).replace("-", "/")}</div>
        <div class="staff">${dayStaff[date]} 人在岗</div>
      </th>`;
    });
    html += `</tr></thead><tbody>`;

    TPL_ORDER.forEach((code) => {
      const first = dates.map((d) => (byDate[d] || []).find((s) => s.template_code === code)).find(Boolean);
      const label = first ? first.template_name : code;
      const time = first ? `${first.start_local}-${first.end_local}` : "";
      html += `<tr><th class="matrix-rowlabel"><div class="tpl">${esc(label)}</div><div class="tm">${esc(time)}</div></th>`;
      dates.forEach((date) => {
        const shift = (byDate[date] || []).find((s) => s.template_code === code);
        html += `<td>${renderShiftCell(shift, date)}</td>`;
      });
      html += `</tr>`;
    });
    html += `</tbody></table></div>`;
    $("#shift-view").innerHTML = html;
  }

  const hourClock = (ms) => new Date(ms + 28800000).toISOString().slice(11, 16);

  function renderShiftCell(shift, date) {
    if (!shift) return `<div class="matrix-cell empty"><div class="cell-empty">该日无此班次</div></div>`;
    const assignments = shift.assignments || [];
    const requirements = shift.requirements || [];
    const gap = Number(shift.gap_count || 0);
    let reqHtml = "";
    if (requirements.length) {
      reqHtml = requirements.map((r) => {
        const g = Number(r.gap_count || 0);
        return `<span class="cell-req ${g ? "gap" : "ok"}">${esc(r.role_label)} ${r.covered_count}/${r.min_count}${g ? ` · 缺${g}` : ""}</span>`;
      }).join("");
    } else {
      reqHtml = `<span class="cell-req">未配置需求</span>`;
    }
    let chips = "";
    const end = Date.parse(shift.end_at);
    for (let from = Date.parse(shift.start_at); from < end; from += 3600000) {
      const to = Math.min(from + 3600000, end);
      const staff = assignments.filter((a) => Date.parse(a.planned_start_at) < to && Date.parse(a.planned_end_at) > from);
      chips += `<div class="matrix-hour"><div class="cell-empty">${hourClock(from)}–${hourClock(to)}</div>
        <div>${staff.map(chip).join("") || '<span class="cell-empty">暂无排班</span>'}</div></div>`;
    }
    return `<div class="matrix-cell ${gap ? "has-gap" : ""}">
      <div class="cell-head">${reqHtml || `<span class="cell-req">—</span>`}${gap ? `<span class="badge red">缺${gap}</span>` : ""}</div>
      <div>${chips}</div>
    </div>`;
  }

  function renderEmployeeView(data) {
    const dates = data.week_dates || [];
    const byDate = data.shifts_by_date || {};
    const employees = data.employees || [];
    const assignments = {};
    dates.forEach((date) => {
      (byDate[date] || []).forEach((shift) => {
        (shift.assignments || []).forEach((assignment) => {
          const key = assignment.employee_id;
          assignments[key] = assignments[key] || {};
          assignments[key][date] = assignments[key][date] || [];
          assignments[key][date].push({ ...assignment, template_code: shift.template_code, template_name: shift.template_name });
        });
      });
    });

    let html = `<div class="matrix-wrap"><table class="week-matrix employee-matrix"><thead><tr><th class="matrix-corner">员工</th>`;
    dates.forEach((date) => {
      const d = new Date(`${date}T00:00:00Z`);
      html += `<th class="matrix-day"><div class="wd">${WEEKDAYS[d.getUTCDay()]}</div><div class="dt">${date.slice(5).replace("-", "/")}</div></th>`;
    });
    html += `</tr></thead><tbody>`;

    employees.forEach((emp) => {
      const cap = Number(emp.weekly_cap_minutes || 1);
      const assigned = Number(emp.assigned_minutes || 0);
      const ratio = Math.min(100, assigned / cap * 100);
      const over = assigned > cap;
      html += `<tr>
        <th class="matrix-rowlabel">
          <div class="emp-info">
            <div class="name"><span class="name-text">${esc(emp.name)}</span><span class="tag ${emp.employment_type === "PART_TIME" ? "pt" : ""}">${emp.employment_type === "PART_TIME" ? "兼职" : "全职"}</span></div>
            <div class="meta" title="${esc(emp.employee_id)}">${esc(emp.employee_id)}</div>
            <div class="skills" title="${esc(emp.skill_text || "")}">${esc(emp.skill_text || "—")}</div>
            <div class="hours"><div class="track"><i class="${over ? "over" : ""}" style="width:${ratio}%"></i></div>
              <div class="cap"><span>${hours(assigned)}</span><span>/ ${hours(cap)}</span></div>
            </div>
          </div>
        </th>`;
      dates.forEach((date) => {
        const list = (assignments[emp.employee_id] || {})[date] || [];
        html += `<td>${renderEmployeeCell(list)}</td>`;
      });
      html += `</tr>`;
    });
    html += `</tbody></table></div>`;
    $("#employee-view").innerHTML = html;
  }

  function renderEmployeeCell(list) {
    if (!list.length) {
      return `<div class="matrix-cell emp-cell"><div class="emp-cell-empty">休</div></div>`;
    }
    const leave = list.some((a) => a.on_leave);
    const shifts = list.flatMap((a) => {
      const cls = TPL_CLASS[a.template_code] || "";
      const tag = a.on_leave ? "请假" : a.source === "SPLIT" ? "接力" : a.source === "REPLACEMENT" ? "顶班" : a.source === "BORROW" ? "借调" : "";
      const blocks = [];
      const end = Date.parse(a.planned_end_at);
      for (let from = Date.parse(a.planned_start_at); from < end; from += 3600000) {
        blocks.push(`<div class="emp-shift ${cls} ${a.on_leave ? "leave" : ""}">
        <span class="code">${TPL_SHORT[a.template_code] || a.template_code}${tag ? ` · ${tag}` : ""}</span>
        <span class="time">${hourClock(from)}–${hourClock(Math.min(from + 3600000, end))}</span>
      </div>`);
      }
      return blocks;
    }).join("");
    return `<div class="matrix-cell emp-cell ${leave ? "has-gap" : ""}">${shifts}</div>`;
  }

  // Tabs
  document.querySelectorAll(".view-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.view = btn.dataset.view;
      document.querySelectorAll(".view-tab").forEach((b) => b.classList.toggle("active", b === btn));
      render();
    });
  });
  $("#btn-refresh").addEventListener("click", () => load().catch((err) => toast(err.message, true)));
  document.addEventListener("keydown", (e) => {
    if (e.key === "1") { state.view = "shift"; document.querySelector('[data-view="shift"]').click(); }
    if (e.key === "2") { state.view = "employee"; document.querySelector('[data-view="employee"]').click(); }
  });

  load().catch((err) => toast(err.message, true));
})();
