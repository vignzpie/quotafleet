"""`usage-poller statusline`: a Claude Code status line command.

Claude Code runs the command on every status refresh with a JSON object on stdin. Since v2.1.80
that object can carry `rate_limits` ({"five_hour": {...}, "seven_day": {...}}) — the same
account-wide numbers the OAuth usage endpoint returns. This command does two things:

1. Record: if rate_limits is present, store them as account windows (week / five_hour) for the
   configured account, at most once per `min_interval_s` (default 60 s, tracked in the settings
   table). The account % then arrives with zero extra API calls; set `[account] source =
   "statusline"` on the hub to use only this data and never poll the OAuth endpoint.
2. Print one compact line built from the DB (no network), e.g.
       62% wk · other 18% · 100% Sun 04:38 · 5h 12%

It never takes long: the SQLite timeout is short, a wall-clock guard cuts everything off after
`budget_ms`, and on any error it prints whatever it can from stdin alone. It always exits 0.

[statusline] options (all optional):
  format          = "{week}% wk · other {other}% · {forecast} · 5h {five_hour}%"
  color           = true        ANSI colors: >= 90 red, >= 75 yellow
  account         = <first configured account>
  record          = true        store rate_limits from stdin
  min_interval_s  = 60          at most one stored reading per this many seconds
  budget_ms       = 300
  device          = <[agent] device, else the [[devices]] entry whose id or name is this hostname>

The format is split on " · "; a segment whose placeholders have no value is left out.
Placeholders: week, other, local, five_hour, forecast, resets_in, model, session_cost,
  device    this machine's $ this week (needs a device, see above), e.g. "$12.34"
  headroom  time until 100% at the forecast pace, e.g. "14h 05m" (left out if not before the reset)
local/other come from analytics.snapshot() (live usage_daily totals for the current week), with the
fresher stdin week % when present; other is never shown below 0.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import signal
import sqlite3
import socket
import string
import sys
import time

UTC = dt.timezone.utc
DEFAULT_FORMAT = "{week}% wk · other {other}% · {forecast} · 5h {five_hour}%"
SEP = " · "
DEFAULTS = {"format": DEFAULT_FORMAT, "color": True, "account": None, "record": True,
            "min_interval_s": 60.0, "budget_ms": 300, "device": None}
SQLITE_TIMEOUT_S = 0.15
RED, YELLOW, RESET = "\033[31m", "\033[33m", "\033[0m"
PLACEHOLDERS = ("week", "other", "local", "five_hour", "forecast", "resets_in", "model", "session_cost",
                "device", "headroom")

# rate_limits key -> window name stored in account_windows (same names the oauth source uses)
WINDOW_KEYS = {"seven_day": "week", "7d": "week", "week": "week", "weekly": "week", "current_week": "week",
               "five_hour": "five_hour", "5h": "five_hour", "session": "five_hour", "current_session": "five_hour"}
PCT_KEYS = ("used_percentage", "used_percent", "utilization", "used_pct", "percent_used", "percentage", "percent",
            "usage", "used")
RESET_KEYS = ("resets_at", "reset_at", "resetsAt", "resetAt", "resets", "reset_time", "resets_at_ms")


class _Timeout(Exception):
    pass


# ---------------------------------------------------------------- parsing stdin

def read_payload(stream) -> dict:
    """The stdin JSON, or {} if absent or malformed."""
    try:
        if stream is None or stream.isatty():
            return {}
        d = json.loads(stream.read() or "{}")
        return d if isinstance(d, dict) else {}
    except (ValueError, OSError, UnicodeDecodeError):
        return {}


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*%?\s*", v)
        return float(m.group(1)) if m else None
    return None


def norm_time(v) -> str | None:
    """ISO string, epoch seconds or epoch ms -> ISO-8601 UTC; anything else -> None."""
    n = None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        n = float(v)
    elif isinstance(v, str) and re.fullmatch(r"\s*\d+(\.\d+)?\s*", v):
        n = float(v)
    try:
        if n is not None:
            return dt.datetime.fromtimestamp(n / 1000 if n > 1e11 else n, UTC).isoformat(timespec="seconds")
        if isinstance(v, str) and v.strip():
            t = dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
            return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(UTC).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _window_name(key: str) -> str | None:
    k = str(key).strip().lower().replace("-", "_").replace(" ", "_")
    if k in WINDOW_KEYS:
        return WINDOW_KEYS[k]
    if k.startswith("seven_day_"):
        return "week_" + k[len("seven_day_"):]
    return None


def _entry_pct(e) -> float | None:
    if not isinstance(e, dict):
        return _num(e)
    for k in PCT_KEYS:
        if k in e and _num(e[k]) is not None:
            return _num(e[k])
    for k in ("remaining_percentage", "remaining_percent", "remaining"):
        if k in e and _num(e[k]) is not None:
            return 100.0 - _num(e[k])
    return None


def _entry_reset(e) -> str | None:
    if not isinstance(e, dict):
        return None
    for k in RESET_KEYS:
        if e.get(k) is not None:
            return norm_time(e[k])
    if _num(e.get("resets_in_seconds")) is not None:
        return (dt.datetime.now(UTC) + dt.timedelta(seconds=_num(e["resets_in_seconds"]))).isoformat(timespec="seconds")
    return None


def parse_rate_limits(payload: dict) -> dict[str, dict]:
    """{window: {"used_pct", "resets_at", "key"}} from payload["rate_limits"], parsed leniently.

    Accepts {"five_hour": {...}, "seven_day": {...}} or a list of {"window"/"type"/"name": ..., ...}.
    Entries without a usable percentage are skipped."""
    rl = payload.get("rate_limits") if isinstance(payload, dict) else None
    if rl is None:
        rl = payload.get("rateLimits") if isinstance(payload, dict) else None
    items: list[tuple[str, object]] = []
    if isinstance(rl, dict):
        items = list(rl.items())
    elif isinstance(rl, list):
        for e in rl:
            if isinstance(e, dict):
                name = e.get("window") or e.get("type") or e.get("name") or e.get("id")
                if name:
                    items.append((str(name), e))
    out: dict[str, dict] = {}
    for key, e in items:
        name = _window_name(key)
        pct = _entry_pct(e) if name else None
        if name is None or pct is None:
            continue
        out[name] = {"used_pct": pct, "resets_at": _entry_reset(e), "key": key}
    return out


def _dig(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


# ---------------------------------------------------------------- DB

def open_db(path: str) -> sqlite3.Connection:
    """A connection with a short busy timeout. Creates the schema only if it is missing."""
    conn = sqlite3.connect(path, timeout=SQLITE_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        from . import db
        db.migrate(conn)
    return conn


def record(conn, account: str, windows: dict[str, dict], *, now: float | None = None,
           min_interval_s: float = 60.0) -> bool:
    """Store the windows unless another reading for this account was stored < min_interval_s ago.
    Returns True if stored."""
    if not windows:
        return False
    now = time.time() if now is None else now
    key = f"statusline_last_insert:{account}"
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        last = float(json.loads(row["value"])) if row else 0.0
        if now - last < min_interval_s:
            conn.rollback()
            return False
        ts = dt.datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds")
        conn.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(now)))
        for name, w in windows.items():
            conn.execute("INSERT INTO account_windows (ts, account, window, used_pct, resets_at, raw) VALUES (?,?,?,?,?,?)",
                         (ts, account, name, float(w["used_pct"]), w.get("resets_at"),
                          json.dumps({"source": "statusline", "key": w.get("key")})))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def _latest_windows(conn, account: str) -> dict:
    from . import analytics
    return analytics.latest_windows(conn, account)


def recent_forecast(conn, cfg, account: str, days: float = 8) -> dict:
    """analytics.forecast (kept for callers of the old name). It only reads the current week's runs,
    so it is fast on a long history; `days` is ignored."""
    from . import analytics
    return analytics.forecast(conn, cfg, account)


def _forecast(conn, cfg, account: str, run_ts: str | None) -> dict:
    """analytics.forecast, cached in settings per latest poll run (it reads the whole run history)."""
    from . import analytics
    key = f"statusline_forecast:{account}"
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        cached = json.loads(row["value"]) if row else None
        if isinstance(cached, dict) and cached.get("run_ts") == run_ts:
            return cached.get("forecast") or {}
    except (sqlite3.Error, ValueError):
        pass
    fc = recent_forecast(conn, cfg, account)
    try:
        conn.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps({"run_ts": run_ts, "forecast": fc})))
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
    return fc


# ---------------------------------------------------------------- values + rendering

def _parse(ts):
    t = norm_time(ts)
    return dt.datetime.fromisoformat(t) if t else None


def _current(w: dict | None, now: dt.datetime) -> dict | None:
    """The window, unless its reset time has already passed (then its % belongs to an old window)."""
    if not w:
        return None
    r = _parse(w.get("resets_at"))
    return None if r is not None and r <= now else w


def this_device(cfg, opts: dict | None = None) -> str | None:
    """Which device this machine is: [statusline] device, else [agent] device, else the configured
    device whose id or name equals the short hostname (case-insensitive)."""
    o = opts if opts is not None else options(cfg)
    if o.get("device"):
        return str(o["device"])
    if getattr(cfg, "this_device", None):
        return cfg.this_device
    try:
        host = socket.gethostname().split(".")[0].lower()
    except OSError:
        return None
    for d in getattr(cfg, "devices", None) or []:
        if host and host in (d.id.lower(), str(d.name).lower()):
            return d.id
    return None


def fmt_duration(seconds: float) -> str:
    m = max(0, int(seconds // 60))
    d, h, mm = m // 1440, (m % 1440) // 60, m % 60
    return f"{d}d {h}h" if d else f"{h}h {mm:02d}m" if h else f"{mm}m"


def gather(payload: dict, conn=None, cfg=None, account: str = "default", *, now: dt.datetime | None = None,
           device: str | None = None) -> dict:
    """Placeholder values (None = unknown) plus a "_severity" per placeholder for coloring."""
    now = (now or dt.datetime.now(UTC)).astimezone(UTC)
    tz = cfg.tz if cfg is not None else UTC
    fresh = parse_rate_limits(payload)
    stored = _latest_windows(conn, account) if conn is not None else {}
    week = _current(fresh.get("week") or stored.get("week"), now)
    five = _current(fresh.get("five_hour") or stored.get("five_hour"), now)
    week_pct = week["used_pct"] if week else None

    local_pct = other = device_usd = None
    fc: dict = {}
    if conn is not None and cfg is not None:
        from . import analytics, db
        snap = analytics.snapshot(conn, cfg, account, now=now)
        latest = db.latest_poll_run(conn, account)
        if week_pct is None and snap["account_pct"] is not None:
            week_pct = snap["account_pct"]
            week = {"used_pct": week_pct, "resets_at": snap["resets_at"]}
        same_week = (not week or not week.get("resets_at")
                     or analytics.same_reset(norm_time(week["resets_at"]), snap["resets_at"]))
        # local is only meaningful once something local has been recorded for this week
        polled = bool(latest and latest.get("resets_at") and analytics.same_reset(latest["resets_at"], snap["resets_at"]))
        if same_week and (snap["by_device"] or polled):
            local_pct = snap["local_pct"]
            if week_pct is not None:
                other = max(0.0, week_pct - local_pct)
        if same_week and device:
            device_usd = snap["by_device"].get(device, 0.0)
        fc = _forecast(conn, cfg, account, latest["ts"] if latest else None)

    forecast = headroom = None
    fc_pct = None
    if fc:
        if fc.get("hits_100_at"):
            hit = _parse(fc["hits_100_at"])
            forecast = "100% " + hit.astimezone(tz).strftime("%a %H:%M")
            headroom = fmt_duration((hit - now).total_seconds())
            fc_pct = 100.0
        elif fc.get("projected_pct_at_reset") is not None:
            fc_pct = float(fc["projected_pct_at_reset"])
            forecast = f"→{fc_pct:.0f}% at reset"
    resets_in = None
    r = _parse(week.get("resets_at")) if week else None
    if r:
        resets_in = fmt_duration((r - now).total_seconds())
    cost = _num(_dig(payload, "cost", "total_cost_usd"))
    model = _dig(payload, "model", "display_name") or _dig(payload, "model", "id")

    def pct(v):
        return None if v is None else f"{v:.0f}"

    return {
        "week": pct(week_pct), "other": pct(other), "local": pct(local_pct),
        "five_hour": pct(five["used_pct"] if five else None), "forecast": forecast, "resets_in": resets_in,
        "model": str(model) if model else None, "session_cost": None if cost is None else f"${cost:,.2f}",
        "device": None if device_usd is None else f"${device_usd:,.2f}", "headroom": headroom,
        "_severity": {"week": week_pct, "five_hour": five["used_pct"] if five else None, "forecast": fc_pct,
                      "headroom": fc_pct},
    }


def _color_for(v: float | None) -> str | None:
    if v is None:
        return None
    return RED if v >= 90 else YELLOW if v >= 75 else None


def render(values: dict, fmt: str = DEFAULT_FORMAT, color: bool = True) -> str:
    sev = values.get("_severity") or {}
    out = []
    for seg in fmt.split(SEP):
        try:
            names = [f for _, f, _, _ in string.Formatter().parse(seg) if f]
        except ValueError:
            continue
        if any(values.get(n) is None for n in names):
            continue
        try:
            text = seg.format(**{n: values[n] for n in names})
        except (KeyError, IndexError, ValueError):
            continue
        if color:
            levels = [sev.get(n) for n in names if sev.get(n) is not None]
            c = _color_for(max(levels)) if levels else None
            if c:
                text = f"{c}{text}{RESET}"
        if text.strip():
            out.append(text)
    return SEP.join(out)


# ---------------------------------------------------------------- command

def options(cfg) -> dict:
    o = dict(DEFAULTS)
    o.update(((getattr(cfg, "raw", None) or {}).get("statusline") or {}))
    return o


def run(config_path: str | None = None, stdin=None, stdout=None, *, now: dt.datetime | None = None,
        cfg=None) -> int:
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    payload: dict = {}
    opts = dict(DEFAULTS)
    line = ""
    old = None
    use_alarm = hasattr(signal, "setitimer") and _main_thread()
    try:
        if use_alarm:
            def _alarm(*_):
                raise _Timeout()
            old = signal.signal(signal.SIGALRM, _alarm)
            signal.setitimer(signal.ITIMER_REAL, DEFAULTS["budget_ms"] / 1000)
        payload = read_payload(stdin)
        if cfg is None:
            from . import config
            cfg = config.load(config_path)
        opts = options(cfg)
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, max(0.05, float(opts["budget_ms"]) / 1000))
        account = opts["account"] or (cfg.accounts[0].id if cfg.accounts else "default")
        conn = open_db(cfg.db)
        try:
            if opts["record"]:
                try:
                    record(conn, account, parse_rate_limits(payload), min_interval_s=float(opts["min_interval_s"]))
                except sqlite3.Error:
                    pass      # locked or read-only: still print
            dev = this_device(cfg, opts) if "{device}" in str(opts["format"]) else None
            line = render(gather(payload, conn, cfg, account, now=now, device=dev), str(opts["format"]),
                          bool(opts["color"]))
        finally:
            conn.close()
    except BaseException as e:  # noqa: BLE001 — a status line must never fail
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
        if isinstance(e, KeyboardInterrupt):
            raise
        try:
            line = render(gather(payload, now=now), str(opts.get("format", DEFAULT_FORMAT)),
                          bool(opts.get("color", True)))
        except Exception:
            line = ""
    finally:
        if use_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            if old is not None:
                signal.signal(signal.SIGALRM, old)
    try:
        stdout.write(line + "\n")
        stdout.flush()
    except (OSError, ValueError):
        pass
    return 0


def _main_thread() -> bool:
    import threading
    return threading.current_thread() is threading.main_thread()
