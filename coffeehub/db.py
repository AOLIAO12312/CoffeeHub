"""SQLite 连接、初始化与轻量仓储工具。"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import config


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    db = sqlite3.connect(str(path or config.DB_PATH), isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA busy_timeout = 5000")
    return db


def init_db(reset: bool = True) -> None:
    """初始化缺失的数据库，并升级已有数据库的覆盖视图。"""
    path = Path(config.DB_PATH)
    initialize = reset or not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if reset:
        for suffix in ("", "-wal", "-shm"):
            target = Path(str(path) + suffix)
            if target.exists():
                target.unlink()
    db = connect(path)
    try:
        if initialize:
            db.executescript(config.SCHEMA_PATH.read_text(encoding="utf-8"))
        if db.execute("PRAGMA user_version").fetchone()[0] < 2:
            coverage = config.SCHEMA_PATH.with_name("coverage_view.sql").read_text(encoding="utf-8")
            db.executescript(f"BEGIN IMMEDIATE;\n{coverage}\nPRAGMA user_version = 2;\nCOMMIT;")
        if initialize:
            db.executescript(config.SEED_PATH.read_text(encoding="utf-8"))
    finally:
        db.close()


def one(db: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
    return db.execute(sql, params).fetchone()


def all_rows(db: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
    return db.execute(sql, params).fetchall()


def dict_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def dict_rows(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def scalar(db: sqlite3.Connection, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
    row = db.execute(sql, params).fetchone()
    if row is None:
        return default
    value = row[0]
    return default if value is None else value


def execute(db: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
    return db.execute(sql, params)
