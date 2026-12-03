"""SQLite log shared by the worker, supervisors and dashboard."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager

from .config import DB_PATH, VAR

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  source TEXT NOT NULL,      -- worker | haiku | grok | dashboard
  kind TEXT NOT NULL,        -- probe | claim | spend | settle | alert | report | error | action
  network TEXT,
  ok INTEGER NOT NULL DEFAULT 1,
  summary TEXT NOT NULL,
  detail TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, ts);
CREATE TABLE IF NOT EXISTS heartbeats (
  component TEXT PRIMARY KEY,
  ts REAL NOT NULL,
  ok INTEGER NOT NULL,
  note TEXT
);
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  ts REAL NOT NULL
);
"""


@contextmanager
def connect():
    VAR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def log(source: str, kind: str, summary: str, *, ok: bool = True,
        network: str | None = None, detail=None) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO events(ts,source,kind,network,ok,summary,detail) VALUES(?,?,?,?,?,?,?)",
            (time.time(), source, kind, network, int(ok), summary[:500],
             json.dumps(detail, default=str)[:20000] if detail is not None else None),
        )


def beat(component: str, ok: bool = True, note: str = "") -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO heartbeats(component,ts,ok,note) VALUES(?,?,?,?) "
            "ON CONFLICT(component) DO UPDATE SET ts=excluded.ts, ok=excluded.ok, note=excluded.note",
            (component, time.time(), int(ok), note[:300]),
        )


def get(key: str, default=None):
    with connect() as c:
        row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def put(key: str, value) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO kv(key,value,ts) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
            (key, json.dumps(value, default=str), time.time()),
        )


def recent(limit: int = 100, kinds: tuple[str, ...] | None = None, since: float = 0) -> list[dict]:
    q = "SELECT * FROM events WHERE ts>=?"
    args: list = [since]
    if kinds:
        q += f" AND kind IN ({','.join('?' * len(kinds))})"
        args += list(kinds)
    q += " ORDER BY ts DESC LIMIT ?"
    args.append(limit)
    with connect() as c:
        rows = c.execute(q, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("detail"):
            try:
                d["detail"] = json.loads(d["detail"])
            except json.JSONDecodeError:
                pass
        out.append(d)
    return out


def heartbeats() -> list[dict]:
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM heartbeats ORDER BY component")]
