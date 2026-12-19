"""HTTP server: dashboard + JSON API + Prometheus metrics + ingest. Stdlib only.

    usage-poller serve                      # binds to [hub] listen (default 127.0.0.1:8787)
    python -m usage_poller.server --demo    # seeds a temp DB with a realistic week and serves it

Endpoints
  GET  /                    dashboard (usage_poller/web/index.html); /static/<file> serves usage_poller/web
  GET  /api/status          {account_id: analytics.status(...)} for every configured account
  GET  /api/runs            ?account=&since=&limit=   poll_runs, downsampled to <= 2000 points (last kept)
  GET  /api/daily           ?since=&until=&device=    usage_daily rows
  GET  /api/account         ?window=&since=&account=  account_windows series
  GET  /api/devices         known devices
  GET  /api/weeks           ?account=&limit=          one row per past week
  GET  /metrics             Prometheus text format
  GET  /healthz             liveness (never needs a token)
  POST /api/ingest          device push (only when an ingest token is configured; else 404)

If [hub] read_token is set, every GET except /healthz needs it: `Authorization: Bearer <t>`, `?token=<t>`
(which also sets an HttpOnly cookie so the dashboard's own requests work), or that cookie.
Every request opens its own SQLite connection, so the threaded server never shares one.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hmac
import http.cookies
import json
import math
import mimetypes
import os
import random
import sqlite3
import sys
import tempfile
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, analytics, db, ingest, poller

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
MAX_BODY = 1024 * 1024          # ingest body limit (bytes)
MAX_POINTS = 2000               # /api/runs downsampling target
STALE_HOURS = 6                 # fallback "stale" threshold when analytics doesn't provide one
COOKIE = "usage_poller_token"
WINDOW_LABELS = {"week": "Weekly (all models)", "week_fable": "Weekly · Fable", "week_opus": "Weekly · Opus",
                 "week_sonnet": "Weekly · Sonnet", "five_hour": "5-hour session", "extra_usage": "Extra usage"}


class HTTPError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


# ---------------------------------------------------------------- data shaping

def downsample(rows: list, n: int = MAX_POINTS) -> list:
    """Evenly thin `rows` to at most n items, always keeping the first and the last."""
    if n <= 0 or len(rows) <= n:
        return rows
    if n == 1:
        return rows[-1:]
    step = (len(rows) - 1) / (n - 1)
    return [rows[round(i * step)] for i in range(n)]


def _latest_windows(conn, account: str) -> dict:
    out = {}
    for r in conn.execute(
            """SELECT w.window, w.used_pct, w.resets_at, w.ts FROM account_windows w
               JOIN (SELECT window, max(ts) ts FROM account_windows WHERE account=? GROUP BY window) m
                 ON m.window = w.window AND m.ts = w.ts
               WHERE w.account=? ORDER BY w.window, w.id""", (account, account)):
        out[r["window"]] = {"used_pct": r["used_pct"], "resets_at": r["resets_at"], "ts": r["ts"]}
    return out


def _fallback_devices(conn, cfg, latest: dict | None, now: dt.datetime) -> list[dict]:
    week = (latest or {}).get("by_device") or {}
    known = {d["id"]: d for d in db.devices(conn)}
    for dc in cfg.devices:
        known.setdefault(dc.id, {"id": dc.id, "name": dc.name, "kind": "pushed" if dc.remote else "collected",
                                 "last_seen": None})
    for dev_id in week:
        known.setdefault(dev_id, {"id": dev_id, "name": dev_id, "kind": "collected", "last_seen": None})
    out = []
    for d in known.values():
        seen = _parse_ts(d.get("last_seen"))
        out.append({"id": d["id"], "name": d.get("name") or d["id"], "kind": d.get("kind") or "collected",
                    "last_seen": d.get("last_seen"), "week_usd": round(float(week.get(d["id"], 0) or 0), 2),
                    "stale": seen is None or (now - seen).total_seconds() > STALE_HOURS * 3600})
    return sorted(out, key=lambda d: (-d["week_usd"], d["id"]))


def _fallback_forecast(conn, account: str, latest: dict | None, now: dt.datetime) -> dict:
    """Linear pace over the last 24h of this week's polls. Used only if analytics.status has no forecast."""
    if not latest or latest.get("account_pct") is None or not latest.get("resets_at"):
        return {}
    since = _iso(now - dt.timedelta(hours=24))
    rows = [r for r in db.poll_runs(conn, since=since, account=account)
            if r["account_pct"] is not None and r["resets_at"] == latest["resets_at"]]
    if len(rows) < 2:
        return {}
    t0, t1 = _parse_ts(rows[0]["ts"]), _parse_ts(rows[-1]["ts"])
    hours = (t1 - t0).total_seconds() / 3600
    if hours < 1:
        return {}
    pace = (rows[-1]["account_pct"] - rows[0]["account_pct"]) / hours
    reset = _parse_ts(latest["resets_at"])
    left = max(0.0, (reset - now).total_seconds() / 3600)
    cur = latest["account_pct"]
    out = {"pace_pct_per_hour": round(pace, 3), "projected_pct_at_reset": round(cur + pace * left, 1),
           "hits_100_at": None, "hours_to_100": None, "basis_hours": round(hours, 1), "method": "linear-24h"}
    if cur >= 100:
        out.update(hours_to_100=0.0, hits_100_at=_iso(now))
    elif pace > 0:
        h = (100 - cur) / pace
        if h <= left:
            out.update(hours_to_100=round(h, 1), hits_100_at=_iso(now + dt.timedelta(hours=h)))
    return out


def status(conn, cfg, account: str) -> dict:
    """analytics.status(), with every contract key filled in so the dashboard never has to guess."""
    try:
        st = dict(analytics.status(conn, cfg, account) or {})
    except Exception as e:  # a broken analytics build must not take the dashboard down
        st = {"error": f"analytics.status failed: {e}"}
    now = _now()
    latest = st.get("latest", None) if "latest" in st else db.latest_poll_run(conn, account)
    st["latest"] = latest
    st.setdefault("account", account)
    st.setdefault("now", _iso(now))
    if st.get("limit_usd") is None:
        st["limit_usd"] = (latest or {}).get("limit_usd") or poller.effective_limit(cfg, conn)
    if not st.get("limit_source"):
        st["limit_source"] = ("calibrated" if cfg.limit_usd == "auto" and db.get_setting(conn, "calibrated_limit_usd")
                              else "default" if cfg.limit_usd == "auto" else "configured")
    if not isinstance(st.get("forecast"), dict) or "forecast" not in st:
        st["forecast"] = _fallback_forecast(conn, account, latest, now)
    st.setdefault("calibration", {})
    if not isinstance(st.get("windows"), dict) or not st.get("windows"):
        st["windows"] = _latest_windows(conn, account)
    if not isinstance(st.get("devices"), list) or "devices" not in st:
        st["devices"] = _fallback_devices(conn, cfg, latest, now)
    st.setdefault("anomalies", [])
    st.setdefault("alerts", [])
    return st


def _fallback_weeks(conn, cfg, account: str, limit: int) -> list[dict]:
    weeks: dict[str, list[dict]] = {}
    for r in db.poll_runs(conn, account=account):
        key = r["resets_at"] or r["week_start"]
        if key:
            weeks.setdefault(key, []).append(r)
    out = []
    for key, rows in weeks.items():
        last = rows[-1]
        pcts = [r["account_pct"] for r in rows if r["account_pct"] is not None]
        out.append({"week_start": last["week_start"], "resets_at": last["resets_at"],
                    "final_account_pct": last["account_pct"], "peak_account_pct": max(pcts) if pcts else None,
                    "local_usd": last["local_usd"], "local_pct": last["local_pct"], "other_pct": last["other_pct"],
                    "by_device": last["by_device"], "polls": len(rows)})
    out.sort(key=lambda w: w["resets_at"] or w["week_start"] or "", reverse=True)
    return out[:limit]


def weeks(conn, cfg, account: str, limit: int = 12) -> list[dict]:
    fn = getattr(analytics, "weeks", None)
    if callable(fn):
        try:
            return list(fn(conn, cfg, account, limit=limit))
        except Exception:
            traceback.print_exc()
    return _fallback_weeks(conn, cfg, account, limit)


def _fmt(v) -> str:
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return "NaN"
    return repr(float(v))


def _label(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def metrics_text(conn, cfg) -> str:
    fams = {
        "usage_poller_account_pct": ("gauge", "Account-wide weekly usage reported by Anthropic (%)"),
        "usage_poller_local_pct": ("gauge", "Known devices' usage this week as % of the weekly limit"),
        "usage_poller_other_pct": ("gauge", "Other devices + web: account % minus known local %"),
        "usage_poller_limit_usd": ("gauge", "Weekly limit in API-equivalent USD used for conversions"),
        "usage_poller_device_week_usd": ("gauge", "Per-device API-equivalent USD this week"),
        "usage_poller_window_pct": ("gauge", "Latest used % of each account limit window"),
        "usage_poller_forecast_hours_to_100": ("gauge", "Forecast hours until 100% (absent if not reached before reset)"),
        "usage_poller_last_poll_timestamp_seconds": ("gauge", "Unix time of the latest poll"),
    }
    samples: dict[str, list[str]] = {k: [] for k in fams}
    for acc in cfg.accounts:
        st = status(conn, cfg, acc.id)
        a = f'account="{_label(acc.id)}"'
        r = st.get("latest") or {}
        if r:
            samples["usage_poller_account_pct"].append(f"{{{a}}} {_fmt(r.get('account_pct'))}")
            samples["usage_poller_local_pct"].append(f"{{{a}}} {_fmt(r.get('local_pct'))}")
            samples["usage_poller_other_pct"].append(f"{{{a}}} {_fmt(r.get('other_pct'))}")
            t = _parse_ts(r.get("ts"))
            if t:
                samples["usage_poller_last_poll_timestamp_seconds"].append(f"{{{a}}} {_fmt(t.timestamp())}")
        if st.get("limit_usd") is not None:
            samples["usage_poller_limit_usd"].append(f"{{{a}}} {_fmt(st['limit_usd'])}")
        for d in st.get("devices") or []:
            samples["usage_poller_device_week_usd"].append(
                f'{{{a},device="{_label(d.get("id"))}"}} {_fmt(d.get("week_usd") or 0)}')
        for name, w in sorted((st.get("windows") or {}).items()):
            samples["usage_poller_window_pct"].append(f'{{{a},window="{_label(name)}"}} {_fmt(w.get("used_pct"))}')
        h = (st.get("forecast") or {}).get("hours_to_100")
        if h is not None:
            samples["usage_poller_forecast_hours_to_100"].append(f"{{{a}}} {_fmt(h)}")
    lines = []
    for name, (typ, help_) in fams.items():
        lines += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}"]
        lines += [name + s for s in samples[name]]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = f"usage-poller/{__version__}"
    protocol_version = "HTTP/1.1"
    cfg = None              # set by make_server()
    quiet = False

    # ----- plumbing
    def log_message(self, fmt, *args):
        if not self.quiet:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj, headers: dict | None = None):
        body = json.dumps(obj, default=str, separators=(",", ":")).encode()
        self._send(status, body, "application/json; charset=utf-8", {"Cache-Control": "no-store", **(headers or {})})

    def _error(self, status: int, message: str):
        self._json(status, {"error": message})

    def _token_from_request(self, query: dict) -> str | None:
        auth = self.headers.get("Authorization") or ""
        if auth[:7].lower() == "bearer ":
            return auth[7:].strip()
        if query.get("token"):
            return query["token"][0]
        cookie = http.cookies.SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return None
        return cookie[COOKIE].value if COOKIE in cookie else None

    @staticmethod
    def _token_ok(given: str | None, expected: str) -> bool:
        return given is not None and hmac.compare_digest(given.encode(), expected.encode())

    # ----- dispatch
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        path = url.path
        extra_headers = {}
        try:
            if path == "/healthz":
                return self._json(200, {"ok": True, "version": __version__, "time": _iso(_now())})
            read_token = ((self.cfg.raw or {}).get("hub") or {}).get("read_token")
            if read_token:
                given = self._token_from_request(query)
                if not self._token_ok(given, str(read_token)):
                    return self._json(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Bearer realm="usage-poller"'})
                if query.get("token"):  # let the dashboard's follow-up requests authenticate via cookie
                    extra_headers["Set-Cookie"] = f"{COOKIE}={given}; Path=/; HttpOnly; SameSite=Strict"
            if path in ("/", "/index.html"):
                return self._static("index.html", extra_headers)
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):], extra_headers)
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            if path == "/metrics":
                with self._conn() as conn:
                    body = metrics_text(conn, self.cfg).encode()
                return self._send(200, body, "text/plain; version=0.0.4; charset=utf-8", {"Cache-Control": "no-store"})
            route = API_GET.get(path)
            if route is None:
                return self._error(404, "not found")
            with self._conn() as conn:
                return self._json(200, route(self, conn, query), extra_headers)
        except HTTPError as e:
            return self._error(e.status, e.message)
        except Exception as e:
            traceback.print_exc()
            return self._error(500, f"internal error: {type(e).__name__}")

    def do_POST(self):
        path = urlsplit(self.path).path
        try:
            if path != "/api/ingest" or not self.cfg.ingest_token:
                self.close_connection = True
                return self._error(404, "not found")
            return self._ingest()
        except HTTPError as e:
            return self._error(e.status, e.message)
        except Exception as e:
            traceback.print_exc()
            return self._error(500, f"internal error: {type(e).__name__}")

    # ----- helpers
    class _Conn:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            self.conn = db.connect(self.path)
            return self.conn

        def __exit__(self, *exc):
            self.conn.close()

    def _conn(self):
        return self._Conn(self.cfg.db)

    def _static(self, rel: str, headers: dict):
        rel = unquote(rel)
        if "\x00" in rel or rel.startswith(("/", "\\")):
            raise HTTPError(404, "not found")
        root = os.path.realpath(WEB_DIR)
        full = os.path.realpath(os.path.join(root, rel))
        if not full.startswith(root + os.sep) or not os.path.isfile(full):
            raise HTTPError(404, "not found")
        with open(full, "rb") as f:
            body = f.read()
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        h = {"Cache-Control": "no-cache", **headers}
        if full.endswith(".html"):
            h["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self'; "
                                            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
        self._send(200, body, ctype, h)

    def _ingest(self):
        self.close_connection = True  # never try to reuse a connection whose body we may not have read
        if not self._token_ok(self._bearer(), str(self.cfg.ingest_token)):
            return self._json(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Bearer realm="usage-poller"'})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise HTTPError(400, "Content-Length required")
        if length < 0:
            raise HTTPError(400, "bad Content-Length")
        if length > MAX_BODY:
            raise HTTPError(413, f"body too large (max {MAX_BODY} bytes)")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise HTTPError(400, "body is not valid JSON")
        if not isinstance(payload, dict):
            raise HTTPError(400, "payload must be a JSON object")
        with self._conn() as conn:
            try:
                result = ingest.apply_payload(conn, payload)
            except (ValueError, KeyError, TypeError) as e:
                raise HTTPError(400, f"bad payload: {e}")
        return self._json(200, {"ok": True, **result})

    def _bearer(self) -> str | None:
        auth = self.headers.get("Authorization") or ""
        return auth[7:].strip() if auth[:7].lower() == "bearer " else None


def _q(query: dict, key: str, default=None):
    v = query.get(key)
    return v[0] if v and v[0] != "" else default


def _q_int(query: dict, key: str, default: int, lo: int = 1, hi: int = 1_000_000) -> int:
    v = _q(query, key)
    if v is None:
        return default
    try:
        n = int(v)
    except ValueError:
        raise HTTPError(400, f"{key} must be an integer")
    return max(lo, min(hi, n))


def _account(h: Handler, query: dict) -> str:
    acc = _q(query, "account", h.cfg.accounts[0].id if h.cfg.accounts else "default")
    if h.cfg.accounts and acc not in {a.id for a in h.cfg.accounts}:
        raise HTTPError(404, f"unknown account {acc!r}")
    return acc


def api_status(h, conn, q):
    return {acc.id: status(conn, h.cfg, acc.id) for acc in h.cfg.accounts}


def api_runs(h, conn, q):
    limit = _q_int(q, "limit", MAX_POINTS, hi=MAX_POINTS)
    rows = db.poll_runs(conn, since=_q(q, "since"), account=_account(h, q))
    return downsample(rows, limit)


def api_daily(h, conn, q):
    return db.usage_daily(conn, since=_q(q, "since"), until=_q(q, "until"), device=_q(q, "device"))


def api_account(h, conn, q):
    rows = db.account_series(conn, window=_q(q, "window", "week"), since=_q(q, "since"), account=_account(h, q))
    return downsample(rows, MAX_POINTS)


def api_devices(h, conn, q):
    return db.devices(conn)


def api_weeks(h, conn, q):
    return weeks(conn, h.cfg, _account(h, q), limit=_q_int(q, "limit", 12, hi=520))


def api_config(h, conn, q):
    """Non-secret settings the dashboard needs (never the tokens)."""
    return {"version": __version__, "timezone": h.cfg.timezone, "accounts": [a.id for a in h.cfg.accounts],
            "devices": [{"id": d.id, "name": d.name, "remote": d.remote} for d in h.cfg.devices],
            "window_labels": WINDOW_LABELS, "ingest_enabled": bool(h.cfg.ingest_token)}


API_GET = {"/api/status": api_status, "/api/runs": api_runs, "/api/daily": api_daily, "/api/account": api_account,
           "/api/devices": api_devices, "/api/weeks": api_weeks, "/api/config": api_config}


def make_server(cfg, host: str = "127.0.0.1", port: int = 8787, quiet: bool = False) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"cfg": cfg, "quiet": quiet})
    db.connect(cfg.db).close()  # create/migrate the schema once up front
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def serve(cfg, host: str | None = None, port: int | None = None) -> None:
    if host is None or port is None:
        h, _, p = cfg.listen.rpartition(":")
        host = host or h or "127.0.0.1"
        port = port if port is not None else int(p or 8787)
    srv = make_server(cfg, host, port)
    shown = f"[{host}]" if ":" in host else host
    print(f"usage-poller dashboard: http://{shown}:{srv.server_address[1]}/", flush=True)
    if cfg.ingest_token:
        print("ingest API enabled: POST /api/ingest", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


# ---------------------------------------------------------------- demo data

DEMO_DEVICES = [  # id, name, kind, $/hour at peak, active hours (local), last seen offset (h)
    ("mac", "MacBook", "collected", 12.0, (9, 23), 0.1),
    ("work-laptop", "Work laptop", "pushed", 11.0, (10, 19), 0.4),
    ("pi", "Raspberry Pi", "collected", 2.2, (0, 24), 9.5),
    ("studio", "Mac Studio", "pushed", 6.0, (14, 22), 1.2),
]
DEMO_LIMIT = 1950.0


def demo_config(db_path: str, **hub):
    from . import config
    return config.load(data={
        "hub": {"db": db_path, "timezone": "UTC", "limit_usd": DEMO_LIMIT, **hub},
        "account": {"id": "default", "source": "none"},
        "devices": [{"id": d[0], "name": d[1], "remote": d[2] == "pushed", "sources": []} for d in DEMO_DEVICES]})


def seed_demo(conn: sqlite3.Connection, now: dt.datetime | None = None, seed: int = 7, past_weeks: int = 5) -> dict:
    """Fill `conn` with ~6 weeks of synthetic multi-device data ending at `now` (UTC). Deterministic per seed."""
    from .models import AccountWindow, PollRun, UsageDay
    rng = random.Random(seed)
    now = (now or _now()).replace(microsecond=0)
    hour0 = now.replace(minute=0, second=0)
    resets = hour0 + dt.timedelta(days=2, hours=7)
    cur_start = resets - dt.timedelta(days=7)
    oldest_week = cur_start - dt.timedelta(days=7 * past_weeks)
    first = min(oldest_week, hour0 - dt.timedelta(days=35)).replace(minute=0, second=0)
    # hourly API-equivalent $ per device (+ "web" for the invisible remainder)
    hours = int((hour0 - first).total_seconds() // 3600) + 1
    week_mood = {}
    spend: dict[str, list[float]] = {d[0]: [] for d in DEMO_DEVICES}
    spend["_web"] = []
    for i in range(hours):
        t = first + dt.timedelta(hours=i)
        wk = (t - first).days // 7
        mood = week_mood.setdefault(wk, 0.55 + rng.random() * 0.7)
        weekend = t.weekday() >= 5
        for dev_id, _, _, peak, (a, b), _ in DEMO_DEVICES:
            on = a <= t.hour < b
            v = peak * mood * (rng.random() ** 1.6) * (1.6 if on else 0.08) * (0.45 if weekend and dev_id == "work-laptop" else 1)
            spend[dev_id].append(round(v, 4))
        spend["_web"].append(round((11.0 if 8 <= t.hour < 22 else 1.0) * mood * rng.random() ** 2, 4))
    # usage_daily: one row per device/source/day
    daily: dict[tuple[str, str], float] = {}
    for dev_id in spend:
        if dev_id == "_web":
            continue
        for i, v in enumerate(spend[dev_id]):
            day = (first + dt.timedelta(hours=i)).date().isoformat()
            daily[(dev_id, day)] = daily.get((dev_id, day), 0) + v
    rows = []
    for (dev_id, day), c in daily.items():
        split = 0.7 if dev_id != "pi" else 1.0
        rows.append(UsageDay(dev_id, "claude_code", day, round(c * split, 2), int(c * split * 52000),
                             {"claude-opus": round(c * split * .8, 2), "claude-sonnet": round(c * split * .2, 2)},
                             sessions=rng.randint(1, 9)))
        if split < 1:
            rows.append(UsageDay(dev_id, "hermes:research", day, round(c * (1 - split), 2), int(c * (1 - split) * 61000),
                                 {"claude-sonnet": round(c * (1 - split), 2)}, sessions=rng.randint(1, 4)))
    db.upsert_usage(conn, rows)
    for dev_id, name, kind, _, _, seen_h in DEMO_DEVICES:
        db.upsert_device(conn, dev_id, name, kind, {"demo": True}, seen_at=_iso(now - dt.timedelta(hours=seen_h)))
    # poll runs: every 3h in past weeks, every 30 min in the current week
    n_runs = 0
    wstart = oldest_week
    while wstart <= cur_start:
        wreset = wstart + dt.timedelta(days=7)
        step = dt.timedelta(minutes=30) if wstart == cur_start else dt.timedelta(hours=3)
        t = wstart + step
        end = min(wreset - dt.timedelta(minutes=1), now)
        wins = []
        while t <= end:
            lo = int((wstart - first).total_seconds() // 3600)
            hi = int((t - first).total_seconds() // 3600)
            frac = ((t - first).total_seconds() % 3600) / 3600
            by_dev = {}
            for dev_id in [d[0] for d in DEMO_DEVICES]:
                s = sum(spend[dev_id][max(lo, 0):hi]) + (spend[dev_id][hi] * frac if hi < hours else 0)
                by_dev[dev_id] = round(s, 2)
            web = sum(spend["_web"][max(lo, 0):hi])
            local = round(sum(by_dev.values()), 2)
            local_pct = round(100 * local / DEMO_LIMIT, 1)
            acct = round(100 * (local + web) / DEMO_LIMIT * (0.97 + rng.random() * 0.06), 0)
            acct = max(acct, local_pct)
            run = PollRun(ts=_iso(t), account="default", week_start=_iso(wstart), resets_at=_iso(wreset),
                          account_pct=acct, local_usd=local, limit_usd=DEMO_LIMIT, local_pct=local_pct,
                          other_pct=round(acct - local_pct, 1), by_device=by_dev, errors=[])
            db.insert_poll_run(conn, run)
            wins.append(AccountWindow(_iso(t), "week", acct, _iso(wreset)))
            n_runs += 1
            t += step
        db.insert_account_windows(conn, wins)
        wstart = wreset
    # other windows, latest snapshot only
    last = db.latest_poll_run(conn)
    ts = last["ts"]
    acct = last["account_pct"] or 0
    db.insert_account_windows(conn, [
        AccountWindow(ts, "five_hour", 38.0, _iso(now + dt.timedelta(hours=2, minutes=40))),
        AccountWindow(ts, "week_opus", round(acct * 0.82), _iso(resets)),
        AccountWindow(ts, "week_sonnet", round(acct * 0.31), _iso(resets)),
        AccountWindow(ts, "extra_usage", 4.0, None),
    ])
    return {"runs": n_runs, "usage_rows": len(rows), "resets_at": _iso(resets), "week_start": _iso(cur_start)}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m usage_poller.server", description="usage-poller dashboard server")
    p.add_argument("--demo", action="store_true", help="seed a temporary DB with a realistic week and serve it")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0, help="0 = pick a free port (default)")
    p.add_argument("--db", help="demo: write the seeded DB here instead of a temp dir (must not exist)")
    p.add_argument("--config", help="non-demo: path to config.toml")
    a = p.parse_args(argv)
    if not a.demo:
        from . import config
        cfg = config.load(a.config)
        serve(cfg, a.host, a.port or None)
        return 0
    tmp = None
    if a.db:
        if os.path.exists(a.db):
            p.error(f"{a.db} already exists; refusing to seed demo data into it")
        path = a.db
    else:
        tmp = tempfile.TemporaryDirectory(prefix="usage-poller-demo-")
        path = os.path.join(tmp.name, "demo.db")
    cfg = demo_config(path)
    conn = db.connect(path)
    info = seed_demo(conn)
    conn.close()
    print(f"demo DB: {path} ({info['runs']} polls, {info['usage_rows']} usage rows)", flush=True)
    try:
        serve(cfg, a.host, a.port)
    finally:
        if tmp:
            tmp.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
