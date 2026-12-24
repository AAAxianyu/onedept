"""车间时间线（SQLite）：异常单、环境事件、暴露量、假设、核查任务、措施、状态留痕。

编号：异常单 T0001、事件 V0001、假设 H0001、任务 K0001、措施 M0001。侦探引用的就是这些编号。
时间统一存 ISO 8601（+08:00）。
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path

CST = dt.timezone(dt.timedelta(hours=8))

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS tickets (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE NOT NULL,
  equipment TEXT, component TEXT, fault_category TEXT, symptom TEXT, stopped INTEGER, urgency TEXT NOT NULL,
  safety_hit INTEGER NOT NULL DEFAULT 0, safety_terms TEXT, shift TEXT, reported_at TEXT NOT NULL,
  started_at TEXT, ended_at TEXT, downtime_min REAL, reporter TEXT, repairer TEXT,
  text TEXT, followup_q TEXT, followup_a TEXT, clues TEXT, extraction TEXT,
  source TEXT NOT NULL, synthetic INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tickets_eq ON tickets(equipment, reported_at);
CREATE INDEX IF NOT EXISTS ix_tickets_time ON tickets(reported_at);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE NOT NULL, kind TEXT NOT NULL, asset TEXT, ts TEXT NOT NULL, shift TEXT,
  label TEXT, attrs TEXT, source TEXT NOT NULL, synthetic INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_time ON events(ts);
CREATE TABLE IF NOT EXISTS exposure (
  date TEXT NOT NULL, shift TEXT NOT NULL, equipment TEXT NOT NULL, run_hours REAL NOT NULL, output INTEGER,
  operator TEXT, source TEXT NOT NULL, synthetic INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (date, shift, equipment)
);
CREATE TABLE IF NOT EXISTS intake_drafts (
  id TEXT PRIMARY KEY, payload TEXT NOT NULL, question TEXT, field TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hypotheses (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE NOT NULL, night_date TEXT NOT NULL, rank INTEGER NOT NULL, system TEXT NOT NULL,
  cause_type TEXT NOT NULL, cause_key TEXT NOT NULL, scope TEXT NOT NULL, statement TEXT NOT NULL,
  evidence_events TEXT NOT NULL, evidence_stats TEXT NOT NULL, confidence TEXT NOT NULL, recommend_check INTEGER NOT NULL,
  check_action TEXT, status TEXT NOT NULL, provider TEXT, model TEXT, request_ids TEXT, detail TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE NOT NULL, hypothesis_id TEXT NOT NULL REFERENCES hypotheses(id),
  what TEXT NOT NULL, assignee TEXT, shift TEXT, due TEXT, status TEXT NOT NULL,
  result_text TEXT, result_by TEXT, result_at TEXT, suggested_verdict TEXT, verdict TEXT, decided_by TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS measures (
  id TEXT PRIMARY KEY, seq INTEGER UNIQUE NOT NULL, hypothesis_id TEXT NOT NULL REFERENCES hypotheses(id),
  task_id TEXT, content TEXT NOT NULL, kind TEXT, owner TEXT, effective_at TEXT, decided_by TEXT,
  status TEXT NOT NULL, fix_ref TEXT, scope TEXT, unconfirmed_note TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, entity TEXT NOT NULL, entity_id TEXT NOT NULL,
  action TEXT NOT NULL, from_status TEXT, to_status TEXT, actor TEXT NOT NULL, note TEXT
);
"""

PREFIX = {"tickets": "T", "events": "V", "hypotheses": "H", "tasks": "K", "measures": "M"}


def now_iso() -> str:
    return dt.datetime.now(CST).isoformat(timespec="seconds")


def to_iso(ts: dt.datetime | str | None) -> str | None:
    if ts is None:
        return None
    if isinstance(ts, str):
        return dt.datetime.fromisoformat(ts).astimezone(CST).isoformat(timespec="seconds")
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=CST)
    return ts.astimezone(CST).isoformat(timespec="seconds")


def parse_ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s)


class DB:
    """线程安全的轻量封装：每个 DB 对象一个连接 + 锁（FastAPI 单进程内够用）。"""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL") if self.path != ":memory:" else None
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def close(self):
        self.conn.close()

    def next_id(self, table: str) -> tuple[str, int]:
        row = self.conn.execute(f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table}").fetchone()
        seq = int(row[0])
        return f"{PREFIX[table]}{seq:04d}", seq

    def q(self, sql: str, args: tuple | list = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple | list = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def audit(self, entity: str, entity_id: str, action: str, actor: str, from_status=None, to_status=None,
              note: str | None = None, ts: str | None = None) -> None:
        self.conn.execute("INSERT INTO audit (ts, entity, entity_id, action, from_status, to_status, actor, note) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          (ts or now_iso(), entity, entity_id, action, from_status, to_status, actor, note))

    def get_setting(self, k: str, default=None):
        r = self.one("SELECT v FROM settings WHERE k=?", (k,))
        return json.loads(r["v"]) if r else default

    def set_setting(self, k: str, v) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO settings (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                              (k, json.dumps(v, ensure_ascii=False)))
            self.conn.commit()
