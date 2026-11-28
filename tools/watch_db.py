"""实时查看 CoffeeHub SQLite 数据库（只读轮询）。

用法：
    .venv\\Scripts\\python.exe tools\\watch_db.py
    .venv\\Scripts\\python.exe tools\\watch_db.py --interval 1
    .venv\\Scripts\\python.exe tools\\watch_db.py --once
    .venv\\Scripts\\python.exe tools\\watch_db.py --table audit_log
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "demo.db"


def connect_readonly(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None, timeout=3)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 3000")
    return db


def print_table(rows: list[sqlite3.Row], title: str) -> None:
    print(f"\n── {title} ──")
    if not rows:
        print("(空)")
        return
    headers = rows[0].keys()

    def cell(value, max_width=52):
        text = str(value if value is not None else "").replace("\n", " ")
        return text if len(text) <= max_width else text[:max_width - 1] + "…"

    data = [{h: cell(row[h]) for h in headers} for row in rows]
    widths = {h: max(len(str(h)), max(len(r[h]) for r in data)) for h in headers}
    print(" | ".join(str(h).ljust(widths[h]) for h in headers))
    print("-+-".join("-" * widths[h] for h in headers))
    for row in data:
        print(" | ".join(row[h].ljust(widths[h]) for h in headers))


def snapshot(db: sqlite3.Connection) -> None:
    print(f"CoffeeHub DB 实时快照 · {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"DB: {DB_PATH}")

    counts = db.execute("""
        SELECT
          (SELECT COUNT(*) FROM change_event)      AS events,
          (SELECT COUNT(*) FROM leave_request)     AS leaves,
          (SELECT COUNT(*) FROM replacement_case)  AS cases,
          (SELECT COUNT(*) FROM candidate_option)  AS candidates,
          (SELECT COUNT(*) FROM negotiation)       AS negotiations,
          (SELECT COUNT(*) FROM schedule_change)   AS changes,
          (SELECT COUNT(*) FROM emergency_plan)    AS plans
    """).fetchone()
    print(f"\n事件 {counts['events']} · 请假 {counts['leaves']} · 案件 {counts['cases']} · "
          f"候选 {counts['candidates']} · 协商 {counts['negotiations']} · 变更单 {counts['changes']} · 预案 {counts['plans']}")

    cost = db.execute("SELECT * FROM v_schedule_cost WHERE period_id = 1").fetchone()
    if cost:
        print(f"周工时 {cost['total_minutes']} 分钟 · 周成本 ¥{cost['total_cost_cents'] / 100:.2f} · "
              f"加班 {cost['overtime_minutes']} 分钟")

    gaps = db.execute("""
        SELECT business_date, role_label, min_count, covered_count, gap_count
          FROM v_shift_requirement_coverage
         WHERE gap_count > 0
         ORDER BY business_date, requirement_id
    """).fetchall()
    print_table(gaps, "当前缺口")

    cases = db.execute("""
        SELECT case_id, business_date, status, strategy, summary, opened_at, closed_at
          FROM replacement_case ORDER BY case_id DESC LIMIT 5
    """).fetchall()
    print_table(cases, "最近案件")

    audit = db.execute("""
        SELECT log_id, action, entity_type, entity_id, created_at
          FROM audit_log ORDER BY log_id DESC LIMIT 8
    """).fetchall()
    print_table(audit, "最近审计")

    steps = db.execute("""
        SELECT run_id, seq, step_type, tool_name, status, created_at
          FROM agent_step ORDER BY step_id DESC LIMIT 8
    """).fetchall()
    print_table(steps, "最近智能体步骤")


def watch_table(db: sqlite3.Connection, table: str) -> None:
    if not table.replace("_", "").isalnum():
        raise SystemExit("表名不合法")
    rows = db.execute(f"SELECT * FROM {table} ORDER BY rowid DESC LIMIT 20").fetchall()
    print_table(rows, f"表 {table} 最近 20 行")
    print("\n按 Ctrl+C 退出；默认每 2 秒刷新。")


def main() -> int:
    parser = argparse.ArgumentParser(description="实时查看 CoffeeHub SQLite 数据库")
    parser.add_argument("--interval", type=float, default=2.0, help="刷新间隔秒数，默认 2")
    parser.add_argument("--once", action="store_true", help="只打印一次")
    parser.add_argument("--table", help="只查看某张表最近 20 行")
    args = parser.parse_args()

    if not DB_PATH.exists():
        print(f"数据库不存在：{DB_PATH}，请先启动服务或运行 run.py --reset")
        return 1

    db = connect_readonly(DB_PATH)
    try:
        while True:
            if os.name == "nt":
                os.system("cls")
            else:
                print("\033[2J\033[H", end="")
            try:
                if args.table:
                    watch_table(db, args.table)
                else:
                    snapshot(db)
            except sqlite3.OperationalError as exc:
                print(f"读取失败：{exc}")
            if args.once:
                break
            print(f"\n每 {args.interval:g}s 刷新 · Ctrl+C 退出")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
