"""`usage-poller mcp`: a minimal, read-only MCP server over stdio (stdlib only).

Transport: JSON-RPC 2.0, one message per line on stdin/stdout; logs go to stderr.
Methods: initialize, notifications/initialized, ping, tools/list, tools/call.

    claude mcp add usage-poller -- usage-poller mcp

Tools (all read-only; every call opens the DB read-only and closes it again):
  get_usage_status   headline numbers + forecast for an account
  get_device_usage   $ this week per device and source
  get_usage_history  one summary per past weekly cycle
  should_i_wait      does a job costing ~$X fit in this week's remaining headroom?
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import sqlite3
import sys
import urllib.parse

from . import __version__

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
UTC = dt.timezone.utc

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603

_ACCOUNT = {"account": {"type": "string", "description": "Account id from the config (default: the first one)"}}
_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

TOOLS = [
    {"name": "get_usage_status", "title": "Claude usage status",
     "description": "Current weekly Claude subscription usage: account-wide %, this tracker's known devices "
                    "(local %), other devices + web, the weekly limit in USD, the 5-hour window, and a forecast "
                    "of when 100% will be reached at the current pace.",
     "inputSchema": {"type": "object", "properties": dict(_ACCOUNT), "additionalProperties": False},
     "annotations": _RO},
    {"name": "get_device_usage", "title": "Usage per device",
     "description": "API-equivalent USD spent this week per device and per source (claude_code, hermes:<profile>, "
                    "codex, ...), with each device's last report time.",
     "inputSchema": {"type": "object", "properties": dict(_ACCOUNT), "additionalProperties": False},
     "annotations": _RO},
    {"name": "get_usage_history", "title": "Weekly usage history",
     "description": "One summary per past weekly cycle, newest first: final and peak account %, local $ and %, "
                    "other devices %, per-device $.",
     "inputSchema": {"type": "object", "properties": {
         **_ACCOUNT, "limit": {"type": "integer", "minimum": 1, "maximum": 104, "description": "Weeks (default 12)"}},
         "additionalProperties": False},
     "annotations": _RO},
    {"name": "should_i_wait", "title": "Should I wait before a big job?",
     "description": "Given the estimated API-equivalent cost of a job in USD, says whether it fits in the weekly "
                    "headroom left before the next reset (also accounting for the current pace), with reasoning. "
                    "Verdict: go, tight or wait.",
     "inputSchema": {"type": "object", "properties": {
         **_ACCOUNT, "estimated_cost_usd": {"type": "number", "minimum": 0, "description": "Estimated job cost, USD"}},
         "required": ["estimated_cost_usd"], "additionalProperties": False},
     "annotations": _RO},
]


class ToolError(Exception):
    """Reported to the client as a tool result with isError: true."""


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- tools

def _iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds") if t else None


def _r(v, n=2):
    return None if v is None else round(float(v), n)


class Tools:
    def __init__(self, cfg=None, config_path: str | None = None, now=None):
        self._cfg, self._config_path, self._now = cfg, config_path, now

    @property
    def cfg(self):
        if self._cfg is None:
            from . import config
            try:
                self._cfg = config.load(self._config_path)
            except FileNotFoundError as e:
                raise ToolError(str(e)) from None
        return self._cfg

    def now(self):
        return (self._now() if callable(self._now) else self._now) or dt.datetime.now(UTC)

    def connect(self):
        path = self.cfg.db
        if path == ":memory:" or not os.path.exists(path):
            # no path in the message: tool output goes to the model and may be shown or logged anywhere
            raise ToolError("no usage database yet; run `usage-poller poll` first")
        uri = "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    def account(self, args: dict) -> str:
        ids = [a.id for a in self.cfg.accounts]
        acc = args.get("account")
        if acc is None or acc == "":
            acc = ids[0] if ids else "default"
        if not isinstance(acc, str) or (ids and acc not in ids):
            raise ToolError(f"unknown account {str(acc)[:64]!r}; configured: {', '.join(ids)}")
        return acc

    def call(self, name: str, args: dict, conn=None) -> dict:
        fn = getattr(self, "tool_" + name, None)
        spec = next((t for t in TOOLS if t["name"] == name), None)
        if fn is None or spec is None:
            raise RpcError(INVALID_PARAMS, f"unknown tool {name[:64]!r}")
        unknown = sorted(set(args) - set(spec["inputSchema"]["properties"]))
        if unknown:
            raise ToolError(f"unknown argument(s): {', '.join(str(u)[:40] for u in unknown[:5])}")
        missing = [k for k in spec["inputSchema"].get("required", []) if k not in args]
        if missing:
            raise ToolError(f"missing argument(s): {', '.join(missing)}")
        own = conn is None
        conn = conn or self.connect()
        try:
            return fn(conn, args)
        except sqlite3.Error as e:
            print(f"usage-poller mcp: {name}: database error: {e}", file=sys.stderr)
            raise ToolError(f"database error ({type(e).__name__}); is the database being migrated? "
                            "try `usage-poller poll`") from None
        finally:
            if own:
                conn.close()

    # --- get_usage_status
    def tool_get_usage_status(self, conn, args):
        from . import analytics
        acc = self.account(args)
        now = self.now()
        st = analytics.status(conn, self.cfg, acc, now=now)
        r = st["latest"] or {}
        snap = st.get("snapshot") or {}  # one consistent view: live local totals + latest account %
        lim = st["limit_usd"]
        week = st["windows"].get("week") or {}
        five = st["windows"].get("five_hour") or {}
        pct = snap.get("account_pct", r.get("account_pct"))
        resets = snap.get("resets_at") or r.get("resets_at") or week.get("resets_at")
        out = {
            "account": acc, "now": _iso(now), "as_of": snap.get("account_pct_ts") or r.get("ts"),
            "week_pct": pct, "resets_at": resets,
            "hours_to_reset": _hours_until(resets, now),
            "local_pct": snap.get("local_pct", r.get("local_pct")), "local_usd": snap.get("local_usd", r.get("local_usd")),
            "other_pct": snap.get("other_pct", r.get("other_pct")),
            "other_usd": snap.get("other_usd") if snap else (None if r.get("other_pct") is None
                                                            else _r(r["other_pct"] / 100 * (r.get("limit_usd") or lim))),
            "limit_usd": lim, "limit_source": st["limit_source"],
            "remaining_usd": None if pct is None else _r(max(0.0, 100 - pct) / 100 * lim),
            "five_hour_pct": five.get("used_pct"), "five_hour_resets_at": five.get("resets_at"),
            "latest_windows": st["windows"],
            "forecast": st["forecast"] or None,
            "anomalies": st["anomalies"],
            "warnings": r.get("errors") or [],
        }
        if not r:
            out["note"] = "no polls yet: run `usage-poller poll` (or install the poll job)"
        return out

    # --- get_device_usage
    def tool_get_device_usage(self, conn, args):
        from . import analytics, db
        acc = self.account(args)
        cfg, now = self.cfg, self.now()
        latest = db.latest_poll_run(conn, acc)
        if latest and latest.get("week_start"):
            start = analytics.parse(latest["week_start"])
        else:
            start = now - dt.timedelta(days=7)
        since = start.astimezone(cfg.tz).date().isoformat()
        by: dict[str, dict] = {}
        for row in db.usage_daily(conn, since=since):
            d = by.setdefault(row["device"], {"week_usd": 0.0, "tokens": 0, "sources": {}})
            d["week_usd"] += row["cost_usd"]
            d["tokens"] += row["tokens"]
            d["sources"][row["source"]] = round(d["sources"].get(row["source"], 0.0) + row["cost_usd"], 2)
        devices = []
        meta = {d["id"]: d for d in analytics.device_rows(conn, cfg, latest, now)}
        for dev_id in sorted(set(by) | set(meta), key=lambda k: -by.get(k, {}).get("week_usd", 0.0)):
            u, m = by.get(dev_id, {"week_usd": 0.0, "tokens": 0, "sources": {}}), meta.get(dev_id, {})
            devices.append({"id": dev_id, "name": m.get("name", dev_id), "kind": m.get("kind"),
                            "last_seen": m.get("last_seen"), "stale": m.get("stale"),
                            "week_usd": round(u["week_usd"], 2), "tokens": u["tokens"], "by_source": u["sources"]})
        total = round(sum(d["week_usd"] for d in devices), 2)
        return {"account": acc, "since_local_date": since, "timezone": cfg.timezone, "total_usd": total,
                "devices": devices}

    # --- get_usage_history
    def tool_get_usage_history(self, conn, args):
        from . import analytics
        acc = self.account(args)
        limit = args.get("limit", 12)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 104:
            raise ToolError("limit must be an integer from 1 to 104")
        return {"account": acc, "weeks": analytics.weeks(conn, self.cfg, acc, limit=limit)}

    # --- should_i_wait
    def tool_should_i_wait(self, conn, args):
        from . import analytics, db
        cost = args.get("estimated_cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or not 0 <= cost <= 1e9:
            raise ToolError("estimated_cost_usd must be a non-negative number")
        acc = self.account(args)
        now = self.now()
        latest = db.latest_poll_run(conn, acc)
        if not latest or latest.get("account_pct") is None:
            raise ToolError("no account % recorded yet, so the headroom is unknown; run `usage-poller poll`")
        lim, _src = analytics.limit_info(conn, self.cfg)
        return should_i_wait(float(cost), float(latest["account_pct"]), lim, latest.get("resets_at"),
                             analytics.forecast(conn, self.cfg, acc, now=now), now,
                             five_hour=analytics.latest_windows(conn, acc).get("five_hour"),
                             as_of=latest["ts"], account=acc)


def _hours_until(ts, now):
    if not ts:
        return None
    from .analytics import parse
    return round(max(0.0, (parse(ts) - now).total_seconds() / 3600), 2)


def should_i_wait(cost: float, pct: float, limit_usd: float, resets_at: str | None, fc: dict, now: dt.datetime,
                  five_hour: dict | None = None, as_of: str | None = None, account: str = "default") -> dict:
    """Pure decision logic, separate so it is easy to test.

    remaining = (100 - pct)% of the limit. If the job costs more: wait for the reset. Otherwise, if the
    current pace (forecast) would also use up what's left before the reset once the job is added: tight.
    Else: go."""
    remaining = max(0.0, (100 - pct) / 100 * limit_usd)
    hours = _hours_until(resets_at, now)
    pace = float(fc.get("pace_pct_per_hour") or 0.0) if fc else 0.0
    expected = pace / 100 * limit_usd * hours if hours is not None else 0.0
    after_job_pct = pct + (cost / limit_usd * 100 if limit_usd else 0.0)
    why = [f"Account is at {pct:.0f}% of a ${limit_usd:,.0f} weekly limit, so about ${remaining:,.2f} is left."]
    when = f" (resets {resets_at}, in {hours:.1f} h)" if hours is not None else ""
    if cost > remaining:
        verdict, fits = "wait", False
        why.append(f"The job (~${cost:,.2f}) is ${cost - remaining:,.2f} more than what's left; "
                   f"wait for the weekly reset{when}, or split it.")
    elif hours is not None and cost + expected > remaining:
        verdict, fits = "tight", True
        why.append(f"The job fits now (would bring the week to ~{after_job_pct:.0f}%), but at the current pace of "
                   f"{pace:.2f} pts/h your other usage adds ~${expected:,.2f} before the reset{when}; together "
                   f"that's ${cost + expected - remaining:,.2f} over. Run it if it matters most, or wait.")
    else:
        verdict, fits = "go", True
        tail = (f" Even with ~${expected:,.2f} more at the current pace ({pace:.2f} pts/h) before the reset{when}, "
                f"${remaining - cost - expected:,.2f} would be left." if hours is not None else "")
        why.append(f"The job fits: it would bring the week to ~{after_job_pct:.0f}%." + tail)
    if five_hour and five_hour.get("used_pct") is not None and float(five_hour["used_pct"]) >= 80:
        why.append(f"Note: the 5-hour window is at {float(five_hour['used_pct']):.0f}%"
                   + (f" (resets {five_hour.get('resets_at')})" if five_hour.get("resets_at") else "")
                   + "; a big job may be paused until it resets.")
    why.append("Dollar figures are API-equivalent estimates; the account % moves in whole points (~1% resolution).")
    return {"account": account, "verdict": verdict, "fits": fits, "estimated_cost_usd": cost,
            "week_pct": pct, "limit_usd": limit_usd, "remaining_usd": round(remaining, 2),
            "expected_other_usage_usd": round(expected, 2), "pace_pct_per_hour": round(pace, 3),
            "week_pct_after_job": round(after_job_pct, 1), "resets_at": resets_at, "hours_to_reset": hours,
            "as_of": as_of, "reasoning": why}


# ---------------------------------------------------------------- JSON-RPC

class Server:
    def __init__(self, tools: Tools | None = None, config_path: str | None = None):
        self.tools = tools or Tools(config_path=config_path)
        self.initialized = False

    def handle(self, msg) -> dict | list | None:
        """One parsed message (or batch) in; the response to write, or None for notifications."""
        if isinstance(msg, list):
            out = [r for r in (self._one(m) for m in msg) if r is not None]
            return out or None if msg else _error(None, INVALID_REQUEST, "empty batch")
        return self._one(msg)

    def handle_line(self, line: str) -> str | None:
        line = line.strip()
        if not line:
            return None
        try:
            msg = json.loads(line)
        except ValueError:
            return json.dumps(_error(None, PARSE_ERROR, "parse error"))
        resp = self.handle(msg)
        return None if resp is None else json.dumps(resp, default=str)

    def _one(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
                return None      # a response to something we never send; ignore
            return _error(msg.get("id") if isinstance(msg, dict) else None, INVALID_REQUEST, "invalid request")
        method, params = msg["method"], msg.get("params") or {}
        is_notification = "id" not in msg
        try:
            result = self._dispatch(method, params if isinstance(params, dict) else {})
        except RpcError as e:
            return None if is_notification else _error(msg.get("id"), e.code, str(e))
        except Exception as e:  # noqa: BLE001
            print(f"usage-poller mcp: {method} failed: {e!r}", file=sys.stderr)
            return None if is_notification else _error(msg.get("id"), INTERNAL_ERROR, "internal error")
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}

    def _dispatch(self, method: str, params: dict):
        if method == "initialize":
            v = params.get("protocolVersion")
            return {"protocolVersion": v if v in SUPPORTED_VERSIONS else PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "usage-poller", "title": "usage-poller", "version": __version__},
                    "instructions": "Read-only view of Claude subscription usage across devices (weekly %, "
                                    "per-device $, forecast). Use should_i_wait before starting a large job."}
        if method == "notifications/initialized":
            self.initialized = True
            return None
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str):
                raise RpcError(INVALID_PARAMS, "tools/call needs a tool name")
            if not isinstance(args, dict):
                raise RpcError(INVALID_PARAMS, "arguments must be an object")
            try:
                data = self.tools.call(name, args)
            except ToolError as e:
                return {"content": [{"type": "text", "text": json.dumps({"error": str(e)})}], "isError": True}
            return {"content": [{"type": "text", "text": json.dumps(data, default=str)}],
                    "structuredContent": json.loads(json.dumps(data, default=str)), "isError": False}
        raise RpcError(METHOD_NOT_FOUND, f"method not found: {method}")


def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def serve(config_path: str | None = None, stdin=None, stdout=None, server: Server | None = None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    srv = server or Server(config_path=config_path)
    for line in stdin:
        out = srv.handle_line(line)
        if out is not None:
            stdout.write(out + "\n")
            stdout.flush()
    return 0
