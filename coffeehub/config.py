"""CoffeeHub 全局配置。"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = BASE_DIR / "data"
DB_PATH = Path(os.getenv("COFFEEHUB_DB", str(DATA_DIR / "demo.db")))
SCHEMA_PATH = Path(__file__).resolve().parent / "sql" / "schema.sql"
SEED_PATH = Path(__file__).resolve().parent / "sql" / "seed.sql"

# 演示固定自然周（与种子数据一致）
DEMO_STORE_ID = os.getenv("COFFEEHUB_STORE", "SZ-NS-01")
DEMO_WEEK_START = os.getenv("COFFEEHUB_WEEK_START", "2026-11-23")
DEMO_BUSINESS_DATE = os.getenv("COFFEEHUB_BUSINESS_DATE", "2026-11-28")
DEMO_EVENT_TIME = os.getenv("COFFEEHUB_EVENT_TIME", "2026-11-27T13:30:00Z")
LOCAL_TZ = timezone(timedelta(hours=8))  # 演示统一 Asia/Shanghai（无夏令时）
PLANNING_SLOT_MINUTES = 60
MIN_REPLACEMENT_HOURS = int(os.getenv("COFFEEHUB_MIN_REPLACEMENT_HOURS", "1"))
if MIN_REPLACEMENT_HOURS not in (1, 2):
    raise ValueError("COFFEEHUB_MIN_REPLACEMENT_HOURS must be 1 or 2")

# DeepSeek / LLM
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()
LLM_ENABLED = os.getenv("LLM_ENABLED", "true").lower() not in {"0", "false", "no"}
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "40"))
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.2"))

__all__ = [
    "BASE_DIR", "DATA_DIR", "DB_PATH", "SCHEMA_PATH", "SEED_PATH",
    "DEMO_STORE_ID", "DEMO_WEEK_START", "DEMO_BUSINESS_DATE", "DEMO_EVENT_TIME",
    "LOCAL_TZ", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL",
    "LLM_ENABLED", "LLM_TIMEOUT_SECONDS", "LLM_TEMPERATURE",
]


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_to_utc(business_date: str, hhmm: str) -> str:
    dt = datetime.strptime(f"{business_date} {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_to_local(iso_utc: str, fmt: str = "%H:%M") -> str:
    dt = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ).strftime(fmt)


def utc_to_local_date(iso_utc: str) -> str:
    return utc_to_local(iso_utc, "%Y-%m-%d")
