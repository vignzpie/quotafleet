"""Get data out of the database: `usage-poller export`.

    usage-poller export [--what daily|runs|weeks|account] [--format csv|json|jsonl] [--since DATE|Nd] [--out FILE]
    usage-poller export --format artifact [--account ID] [--since ...] [--out FILE]

what
  daily     usage_daily: one row per device x source x local date (cost, tokens, sessions, models)
  runs      poll_runs: every poll (account %, local %, other %, by_device)
  weeks     one summary per weekly cycle (same as /api/weeks), oldest first
  account   account_windows: every fetch of the account-wide limit windows

format
  csv       header + rows; nested values (models, by_device, errors) are JSON strings
  json      one JSON array
  jsonl     one JSON object per line
  artifact  {"rows": [...], "meta": [{"label", "value"}, ...]} with the latest poll per local day
            (date, at, account_pct, local_pct, other_pct, local_usd, limit_usd), for embedding in
            external dashboards. Uses one account (--account, default the first configured).

--since takes a local date (YYYY-MM-DD) or a relative "30d". Nothing is ever written to the DB.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import sys
import tempfile

from . import __version__, analytics, db

WHATS = ("daily", "runs", "weeks", "account")
FORMATS = ("csv", "json", "jsonl", "artifact")
ARTIFACT_FIELDS = ("date", "at", "account_pct", "local_pct", "other_pct", "local_usd", "limit_usd")


def parse_since(spec: str | None, cfg, *, today: dt.date | None = None) -> dt.date | None:
    """'2026-12-01' -> that date; '30d' -> 30 days before today (in the hub's timezone)."""
    if not spec:
        return None
    m = re.fullmatch(r"\s*(\d+)\s*d\s*", spec)
    if m:
        today = today or dt.datetime.now(cfg.tz).date()
        return today - dt.timedelta(days=int(m.group(1)))
    try:
        return dt.date.fromisoformat(spec.strip())
    except ValueError:
        raise ValueError(f"--since must be YYYY-MM-DD or a number of days like 30d, not {spec!r}") from None


def _since_utc(since: dt.date | None, cfg) -> dt.datetime | None:
    """Start of the local day `since`, as an aware datetime."""
    return None if since is None else dt.datetime.combine(since, dt.time(), tzinfo=cfg.tz)


def _accounts(cfg, account: str | None) -> list[str]:
    ids = [a.id for a in cfg.accounts]
    if account:
        if account not in ids:
            raise ValueError(f"no account {account!r} in config (have: {', '.join(ids)})")
        return [account]
    return ids


def _after(ts: str | None, start: dt.datetime | None) -> bool:
    if start is None:
        return True
    t = analytics.parse(ts)
    return t is not None and t >= start


def rows_daily(conn, cfg, since=None, account=None) -> list[dict]:
    return db.usage_daily(conn, since=since.isoformat() if since else None)


def rows_runs(conn, cfg, since=None, account=None) -> list[dict]:
    start = _since_utc(since, cfg)
    out = []
    for acc in _accounts(cfg, account):
        out += [r for r in db.poll_runs(conn, account=acc) if _after(r["ts"], start)]
    return sorted(out, key=lambda r: (analytics.parse(r["ts"]), r["account"]))


def rows_weeks(conn, cfg, since=None, account=None) -> list[dict]:
    start = _since_utc(since, cfg)
    out = []
    for acc in _accounts(cfg, account):
        for w in analytics.weeks(conn, cfg, acc, limit=0):
            if _after(w["resets_at"], start):
                out.append({"account": acc, **w})
    return sorted(out, key=lambda w: (analytics.parse(w["resets_at"]), w["account"]))


def rows_account(conn, cfg, since=None, account=None) -> list[dict]:
    start = _since_utc(since, cfg)
    accs = _accounts(cfg, account) if account else None
    q, a = "SELECT ts, account, window, used_pct, resets_at FROM account_windows", []
    if accs:
        q += " WHERE account = ?"; a.append(accs[0])
    rows = [dict(r) for r in conn.execute(q + " ORDER BY ts, account, window", a)]
    return [r for r in rows if _after(r["ts"], start)]


ROWS = {"daily": rows_daily, "runs": rows_runs, "weeks": rows_weeks, "account": rows_account}


def artifact(conn, cfg, since=None, account=None, *, now: dt.datetime | None = None) -> dict:
    """Latest poll per local day for one account. A poll with an account % wins over a later one
    without (e.g. the account source failed that run); days with only local-only polls keep the latest."""
    acc = _accounts(cfg, account)[0]
    start = _since_utc(since, cfg)
    by_day: dict[str, dict] = {}
    for r in db.poll_runs(conn, account=acc):
        t = analytics.parse(r["ts"])
        if t is None or (start and t < start):
            continue
        day = t.astimezone(cfg.tz).date().isoformat()
        prev = by_day.get(day)
        if prev is not None and prev["account_pct"] is not None and r["account_pct"] is None:
            continue
        by_day[day] = {"date": day, "at": r["ts"], "account_pct": r["account_pct"], "local_pct": r["local_pct"],
                       "other_pct": r["other_pct"], "local_usd": r["local_usd"], "limit_usd": r["limit_usd"]}
    now = now or dt.datetime.now(dt.timezone.utc)
    meta = [
        {"label": "how", "value": "Latest usage-poller poll per local day: account-wide weekly % from Anthropic, "
                                  "known local usage ($) from every configured device, and other devices + web "
                                  "= account % - local $ / weekly limit $."},
        {"label": "account", "value": acc},
        {"label": "timezone", "value": cfg.timezone},
        {"label": "generated_at", "value": now.isoformat(timespec="seconds")},
        {"label": "usage-poller", "value": __version__},
    ]
    return {"rows": [by_day[k] for k in sorted(by_day)], "meta": meta}


def _cell(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True)
    return "" if v is None else v


def render(rows: list[dict], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(rows, indent=1) + "\n"
    if fmt == "jsonl":
        return "".join(json.dumps(r) + "\n" for r in rows)
    if fmt == "csv":
        cols: list[str] = []
        for r in rows:
            cols += [k for k in r if k not in cols]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: _cell(r.get(k)) for k in cols})
        return buf.getvalue()
    raise ValueError(f"format must be one of {FORMATS}, not {fmt!r}")


def export(conn, cfg, what: str | None = None, fmt: str = "csv", since: str | None = None,
           account: str | None = None) -> str:
    """Return the export as text."""
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {FORMATS}, not {fmt!r}")
    since_d = parse_since(since, cfg)
    if fmt == "artifact":
        if what is not None:
            raise ValueError("--format artifact has a fixed shape; drop --what")
        return json.dumps(artifact(conn, cfg, since_d, account), indent=1) + "\n"
    what = what or "daily"
    if what not in WHATS:
        raise ValueError(f"what must be one of {WHATS}, not {what!r}")
    return render(ROWS[what](conn, cfg, since_d, account), fmt)


def write(text: str, out: str | None) -> None:
    """Write to `out` atomically (temp file + rename), or to stdout when out is None or '-'."""
    if not out or out == "-":
        sys.stdout.write(text)
        return
    path = os.path.abspath(os.path.expanduser(out))
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".export-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
