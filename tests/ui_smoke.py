"""可选的浏览器端到端冒烟测试（需要 playwright 与本地 Chrome）。"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

from playwright.sync_api import sync_playwright

BASE = os.getenv("COFFEEHUB_UI_SMOKE_URL", "http://127.0.0.1:8000")
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def reset_db() -> None:
    req = urllib.request.Request(f"{BASE}/api/reset", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def main() -> int:
    errors: list[str] = []
    reset_db()
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME, headless=True)
        page = browser.new_page(viewport={"width": 1500, "height": 1400})
        page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
        page.on("console", lambda msg: errors.append(f"console: {msg.text}")
                if msg.type == "error" else None)
        page.on("dialog", lambda dialog: dialog.accept())

        page.goto(BASE, wait_until="networkidle")
        assert page.locator("#kpis .kpi").count() == 6
        assert page.locator(".shift-card").count() == 4
        print("homepage OK")

        # 周视图切换：周二 → 周六
        page.locator('[data-date="2026-11-24"]').click()
        page.wait_for_function(
            "document.querySelector('#shift-date-badge')?.textContent?.includes('2026-11-24')",
            timeout=10_000,
        )
        assert "周二" in page.locator("#shift-board-title").inner_text()
        assert page.locator(".shift-card").count() == 4
        print("day switch OK:", page.locator("#shift-board-title").inner_text())
        page.locator('[data-date="2026-11-28"]').click()
        page.wait_for_function(
            "document.querySelector('#shift-date-badge')?.textContent?.includes('2026-11-28')",
            timeout=10_000,
        )

        # 手动请假 → 拒绝 → 顺延 → 同意
        page.locator("#btn-trigger").click()
        page.locator("[data-action=leave-decision][data-decision=approve]").wait_for(timeout=60_000)
        assert page.locator(".pending-card").count() == 0
        page.locator("[data-action=leave-decision][data-decision=approve]").click()
        page.wait_for_selector(".pending-card", timeout=60_000)
        print("pending card OK:", page.locator(".pending-name").inner_text())
        plans = page.locator(".candidate-list .candidate.eligible")
        assert plans.count() >= 2
        assert "CP-SAT" in plans.first.inner_text()
        assert "预计净变化" in plans.nth(1).inner_text()
        print("multiple solver plans OK")
        page.locator("[data-action=reply][data-reply=decline]").click()
        page.wait_for_function(
            "document.querySelector('.pending-name')?.textContent?.includes('吴强')",
            timeout=60_000,
        )
        print("fallback to EMP009 OK")
        page.locator("[data-action=reply][data-reply=accept]").click()
        page.wait_for_selector(".change-card", timeout=60_000)
        assert "¥68.00" in page.locator(".delta").inner_text()
        print("change order OK:", page.locator(".change-title").inner_text())
        page.screenshot(path="ui-smoke-scenario1.png", full_page=True)

        # 场景三：重置 → 预设 → 审批
        page.locator("#btn-reset").click()
        page.wait_for_timeout(800)
        page.locator("[data-preset=scenario3]").click()
        page.wait_for_selector(".plan-card", timeout=90_000)
        print("plan card OK:", page.locator(".plan-title").inner_text())
        page.locator("[data-action=approve]").click()
        page.wait_for_selector(".change-card", timeout=90_000)
        print("approval execution OK:", page.locator(".change-title").inner_text())
        page.screenshot(path="ui-smoke-extreme.png", full_page=True)

        # EMP010 中午请假：午间收银缺口 → 候选周杰
        page.locator("#btn-reset").click()
        page.wait_for_timeout(900)
        page.locator("[data-preset=emp010]").click()
        page.locator("[data-action=leave-decision][data-decision=approve]").wait_for(timeout=90_000)
        page.goto(f"{BASE}/events", wait_until="networkidle")
        page.locator(".event-item").first.click()
        page.locator("[data-action=leave-decision][data-decision=approve]").click()
        page.wait_for_selector(".detail-pending", timeout=90_000)
        pending_name = page.locator(".detail-pending .who").inner_text()
        assert "周杰" in pending_name, pending_name
        print("EMP010 midday gap OK, pending:", pending_name)
        page.screenshot(path="ui-smoke-emp010.png", full_page=True)

        # 周排班总览：班次视角 / 员工视角
        page.goto(f"{BASE}/schedule", wait_until="networkidle")
        assert page.locator("#shift-view .week-matrix tbody tr").count() == 4
        assert page.locator("#shift-view .matrix-hour").get_by_text("07:00–08:00", exact=True).count() > 0
        page.locator('[data-view="employee"]').click()
        page.wait_for_timeout(400)
        assert page.locator("#employee-view tbody tr").count() == 10
        assert page.locator("#employee-view .emp-shift").count() > 30
        print("week schedule page OK, employee rows:", page.locator("#employee-view tbody tr").count())
        page.screenshot(path="ui-smoke-week.png", full_page=True)

        # 请假事件中心：列表 → 详情 → 模拟员工同意
        page.goto(f"{BASE}/events", wait_until="networkidle")
        assert page.locator(".event-item").count() >= 1
        page.locator(".event-item").first.click()
        page.wait_for_selector(".detail-pending", timeout=15_000)
        page.locator('[data-action="reply"][data-reply="accept"]').click()
        page.wait_for_selector(".detail-change", timeout=30_000)
        print("events page reply OK:", page.locator(".detail-title").inner_text())
        page.screenshot(path="ui-smoke-events.png", full_page=True)

        page.goto(BASE, wait_until="networkidle")
        page.locator("[data-preset=relay]").click()
        page.get_by_role("heading", name="小时接力", exact=True).wait_for(timeout=60_000)
        assert page.get_by_text("07:00–09:00 · 孙丽（EMP008）", exact=True).count() >= 1
        page.locator("[data-action=reply][data-reply=accept]").click()
        page.wait_for_function(
            "document.querySelector('.pending-name')?.textContent?.includes('王芳')",
            timeout=60_000,
        )
        assert page.locator(".change-card").count() == 0
        page.locator("[data-action=reply][data-reply=accept]").click()
        page.wait_for_selector(".change-card", timeout=60_000)
        assert "接力" in page.locator(".change-card .change-sub").inner_text()
        assert page.locator(".change-card .change-item").count() == 3
        print("hourly relay confirms both segments before writing")

        browser.close()

    if errors:
        print("JS errors:")
        for err in errors:
            print(" -", err)
        return 1
    print("UI smoke test PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
