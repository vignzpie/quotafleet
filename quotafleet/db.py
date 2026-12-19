"""The central SQLite store. Every device's numbers end up here, whether the hub
collected them itself or a device pushed them through the ingest API.

Tables
  devices            one row per device id (from config or first seen via ingest)
  usage_daily        device x source x local date -> cost/tokens (upserted, so re-collecting is safe)
  account_windows    every fetch of Anthropic's account-wide limit windows
  poll_runs          what each poll concluded (account %, local %, other devices %)
  settings           key/value (e.g. calibrated limit, last alert sent)
  alerts             notifications sent (key is unique per account, used to dedupe)

Schema versions (PRAGMA user_version). SCHEMA creates the latest tables; MIGRATIONS[v] brings a
database from v-1 to v. Every step is idempotent, so re-running one is harmless.
  1  initial tables
  2  indexes on usage_daily(date) and alerts(account, kind, ts); drop "(covered by ...)" placeholders
  3  partial index on poll_runs with an account %, index on poll_runs(account, resets_at)
"""
from __future__ import annotations

import json
import os
import sqlite3
from typing import Iterable

from .models import AccountWindow, PollRun, UsageDay

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'collected',   -- 'collected' (hub pulls) | 'pushed' (agent mode)
  last_seen TEXT,
  meta TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS usage_daily (
  device TEXT NOT NULL,
  source TEXT NOT NULL,
  date TEXT NOT NULL,
  cost_usd REAL NOT NULL,
  tokens INTEGER NOT NULL DEFAULT 0,
  sessions INTEGER NOT NULL DEFAULT 0,
  models TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  PRIMARY KEY (device, source, date)
);
CREATE TABLE IF NOT EXISTS account_windows (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  account TEXT NOT NULL DEFAULT 'default',
  window TEXT NOT NULL,
  used_pct REAL NOT NULL,
  resets_at TEXT,
  raw TEXT
);
CREATE INDEX IF NOT EXISTS account_windows_ts ON account_windows (account, window, ts);
CREATE TABLE IF NOT EXISTS poll_runs (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  account TEXT NOT NULL DEFAULT 'default',
  week_start TEXT,
  resets_at TEXT,
  account_pct REAL,
  local_usd REAL NOT NULL,
  limit_usd REAL NOT NULL,
  local_pct REAL NOT NULL,
  other_pct REAL,
  by_device TEXT NOT NULL DEFAULT '{}',
  errors TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS poll_runs_ts ON poll_runs (account, ts);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  account TEXT NOT NULL DEFAULT 'default',
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  message TEXT NOT NULL,
  UNIQUE (account, key)
);
"""

MIGRATIONS: dict[int, str] = {
    2: """
CREATE INDEX IF NOT EXISTS usage_daily_date ON usage_daily (date, device);
CREATE INDEX IF NOT EXISTS alerts_kind_ts ON alerts (account, kind, ts);
DELETE FROM alerts WHERE message LIKE '(covered by %';
""",
    3: """
CREATE INDEX IF NOT EXISTS poll_runs_pct ON poll_runs (account, ts) WHERE account_pct IS NOT NULL;
CREATE INDEX IF NOT EXISTS poll_runs_resets ON poll_runs (account, resets_at);
""",
}


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        migrate(conn)
    except Exception:
        conn.close()
        raise
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """Create missing tables, then apply every migration newer than the DB's user_version.
    Returns the resulting version."""
    conn.executescript(SCHEMA)
    (v,) = conn.execute("PRAGMA user_version").fetchone()
    for step in range(v + 1, SCHEMA_VERSION + 1):
        if step in MIGRATIONS:
            conn.executescript(MIGRATIONS[step])
        conn.execute(f"PRAGMA user_version={step}")
        conn.commit()
    return max(v, SCHEMA_VERSION)


# ---------- writes ----------

def upsert_device(conn, dev_id: str, name: str, kind: str = "collected", meta: dict | None = None,
                  seen_at: str | None = None) -> None:
    conn.execute(
        """INSERT INTO devices (id, name, kind, last_seen, meta) VALUES (?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind,
             last_seen=coalesce(excluded.last_seen, devices.last_seen), meta=excluded.meta""",
        (dev_id, name, kind, seen_at, json.dumps(meta or {})))
    conn.commit()


def upsert_usage(conn, rows: Iterable[UsageDay]) -> int:
    n = 0
    for r in rows:
        conn.execute(
            """INSERT INTO usage_daily (device, source, date, cost_usd, tokens, sessions, models, updated_at)
               VALUES (?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))
               ON CONFLICT(device, source, date) DO UPDATE SET cost_usd=excluded.cost_usd,
                 tokens=excluded.tokens, sessions=excluded.sessions, models=excluded.models,
                 updated_at=excluded.updated_at""",
            (r.device, r.source, r.date, float(r.cost_usd), int(r.tokens), int(r.sessions), json.dumps(r.models)))
        n += 1
    conn.commit()
    return n


def insert_account_windows(conn, wins: Iterable[AccountWindow]) -> None:
    for w in wins:
        conn.execute("INSERT INTO account_windows (ts, account, window, used_pct, resets_at, raw) VALUES (?,?,?,?,?,?)",
                     (w.ts, w.account, w.window, float(w.used_pct), w.resets_at, json.dumps(w.raw) if w.raw else None))
    conn.commit()


def latest_window_ts(conn, account: str, window: str) -> str | None:
    """ts of the newest stored reading of one account window, or None."""
    r = conn.execute("SELECT ts FROM account_windows WHERE account=? AND window=? ORDER BY ts DESC LIMIT 1",
                     (account, window)).fetchone()
    return r["ts"] if r else None


def insert_new_account_windows(conn, wins: Iterable[AccountWindow]) -> int:
    """Like insert_account_windows, but skip a window whose ts equals the newest stored ts for the same
    (account, window): a replayed reading (e.g. [account] source = "statusline") is stored once.
    Returns how many rows were inserted."""
    new = [w for w in wins if latest_window_ts(conn, w.account, w.window) != w.ts]
    insert_account_windows(conn, new)
    return len(new)


def insert_poll_run(conn, r: PollRun) -> int:
    cur = conn.execute(
        """INSERT INTO poll_runs (ts, account, week_start, resets_at, account_pct, local_usd, limit_usd,
             local_pct, other_pct, by_device, errors) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (r.ts, r.account, r.week_start, r.resets_at, r.account_pct, r.local_usd, r.limit_usd, r.local_pct,
         r.other_pct, json.dumps(r.by_device), json.dumps(r.errors)))
    conn.commit()
    return cur.lastrowid


def set_setting(conn, key: str, value) -> None:
    conn.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, json.dumps(value)))
    conn.commit()


def get_setting(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


# ---------- reads ----------

def devices(conn) -> list[dict]:
    return [dict(r, meta=json.loads(r["meta"])) for r in conn.execute("SELECT * FROM devices ORDER BY id")]


def usage_by_device_since(conn, since_date: str) -> dict[str, float]:
    """device -> total cost from since_date (inclusive, local date) onward."""
    return {r["device"]: r["c"] for r in conn.execute(
        "SELECT device, sum(cost_usd) c FROM usage_daily WHERE date >= ? GROUP BY device", (since_date,))}


def has_usage(conn) -> bool:
    return conn.execute("SELECT 1 FROM usage_daily LIMIT 1").fetchone() is not None


def usage_by_date_device(conn, since: str | None = None) -> list[tuple[str, str, float]]:
    """(date, device, cost) totals per local date and device, oldest first."""
    q, a = "SELECT date, device, sum(cost_usd) c FROM usage_daily", []
    if since:
        q += " WHERE date >= ?"; a.append(since)
    return [(r["date"], r["device"], r["c"]) for r in conn.execute(q + " GROUP BY date, device ORDER BY date", a)]


def usage_total_since(conn, since_date: str, device: str | None = None, until_date: str | None = None) -> float:
    """Total cost from since_date (inclusive, local date) onward, optionally before until_date
    (exclusive) and for one device."""
    q, a = "SELECT coalesce(sum(cost_usd), 0) FROM usage_daily WHERE date >= ?", [since_date]
    if until_date:
        q += " AND date < ?"; a.append(until_date)
    if device:
        q += " AND device = ?"; a.append(device)
    return float(conn.execute(q, a).fetchone()[0])


PCT_RUN_COLS = "id, ts, account, week_start, resets_at, account_pct, local_usd, limit_usd, local_pct, other_pct"


def pct_runs(conn, account: str = "default", since: str | None = None, light: bool = False) -> list[dict]:
    """poll_runs that carry an account %, oldest first (uses the poll_runs_pct partial index).
    light=True leaves out by_device and errors (no JSON decoding), for scans over many weeks."""
    q = f"SELECT {PCT_RUN_COLS if light else '*'} FROM poll_runs WHERE account=? AND account_pct IS NOT NULL"
    a = [account]
    if since:
        q += " AND ts >= ?"; a.append(since)
    rows = conn.execute(q + " ORDER BY ts", a)
    if light:
        return [dict(r) for r in rows]
    return [dict(r, by_device=json.loads(r["by_device"]), errors=json.loads(r["errors"])) for r in rows]


def latest_pct_run(conn, account: str = "default") -> dict | None:
    r = conn.execute("SELECT * FROM poll_runs WHERE account=? AND account_pct IS NOT NULL ORDER BY ts DESC LIMIT 1",
                     (account,)).fetchone()
    return dict(r, by_device=json.loads(r["by_device"]), errors=json.loads(r["errors"])) if r else None


def latest_windows(conn, account: str = "default") -> dict[str, dict]:
    """{window: {used_pct, resets_at, ts}} of each window's newest reading. Skip-scans the
    (account, window, ts) index, so it stays fast with hundreds of thousands of readings."""
    out, w = {}, ""
    while True:
        r = conn.execute("SELECT min(window) FROM account_windows WHERE account=? AND window > ?",
                         (account, w)).fetchone()
        if r is None or r[0] is None:
            return out
        w = r[0]
        row = conn.execute("""SELECT used_pct, resets_at, ts FROM account_windows WHERE account=? AND window=?
                              ORDER BY ts DESC, id DESC LIMIT 1""", (account, w)).fetchone()
        out[w] = {"used_pct": row["used_pct"], "resets_at": row["resets_at"], "ts": row["ts"]}


def usage_daily(conn, since: str | None = None, until: str | None = None, device: str | None = None) -> list[dict]:
    q, a = "SELECT * FROM usage_daily WHERE 1=1", []
    if since:
        q += " AND date >= ?"; a.append(since)
    if until:
        q += " AND date <= ?"; a.append(until)
    if device:
        q += " AND device = ?"; a.append(device)
    q += " ORDER BY date, device, source"
    return [dict(r, models=json.loads(r["models"])) for r in conn.execute(q, a)]


def account_series(conn, window: str = "week", since: str | None = None, account: str = "default") -> list[dict]:
    q, a = "SELECT ts, used_pct, resets_at FROM account_windows WHERE account=? AND window=?", [account, window]
    if since:
        q += " AND ts >= ?"; a.append(since)
    return [dict(r) for r in conn.execute(q + " ORDER BY ts", a)]


def poll_runs(conn, since: str | None = None, account: str = "default", limit: int | None = None) -> list[dict]:
    q, a = "SELECT * FROM poll_runs WHERE account=?", [account]
    if since:
        q += " AND ts >= ?"; a.append(since)
    q += " ORDER BY ts"
    rows = [dict(r, by_device=json.loads(r["by_device"]), errors=json.loads(r["errors"])) for r in conn.execute(q, a)]
    return rows[-limit:] if limit else rows


def latest_poll_run(conn, account: str = "default") -> dict | None:
    r = conn.execute("SELECT * FROM poll_runs WHERE account=? ORDER BY ts DESC LIMIT 1", (account,)).fetchone()
    return dict(r, by_device=json.loads(r["by_device"]), errors=json.loads(r["errors"])) if r else None
