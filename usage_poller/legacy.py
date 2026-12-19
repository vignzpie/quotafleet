"""Import the v0.1 data/snapshots.jsonl (written by legacy_poll.py) into the SQLite DB.

Each line becomes one poll_runs row plus account_windows rows ("week", and "week_fable" when
present). by_device is derived from the v0.1 "local" keys:
  "<dev>_claude_code" -> <dev>        "hermes_<profile>" -> "mac"        anything else -> the key
Idempotent: lines whose ts already exists in poll_runs (for that account) are skipped.
"""
from __future__ import annotations

import json

from . import db
from .models import AccountWindow, PollRun

DEFAULT_LIMIT = 1950.0


def device_for(key: str) -> str:
    if key.endswith("_claude_code"):
        return key[: -len("_claude_code")] or key
    if key.startswith("hermes_"):
        return "mac"
    return key


def by_device(local: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for k, v in (local or {}).items():
        try:
            out[device_for(k)] = out.get(device_for(k), 0.0) + float(v or 0)
        except (TypeError, ValueError):
            continue
    return {k: round(v, 2) for k, v in out.items()}


def import_jsonl(conn, path: str, account: str = "default") -> dict:
    """Returns counts: lines, imported, skipped_existing, skipped_incomplete, invalid, account_windows."""
    seen = {r["ts"] for r in conn.execute("SELECT ts FROM poll_runs WHERE account=?", (account,))}
    c = {"lines": 0, "imported": 0, "skipped_existing": 0, "skipped_incomplete": 0, "invalid": 0,
         "account_windows": 0}
    limit = DEFAULT_LIMIT
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            c["lines"] += 1
            try:
                s = json.loads(line)
                ts = s["ts"]
                if not isinstance(s, dict) or not isinstance(ts, str):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                c["invalid"] += 1
                continue
            if s.get("limit_usd"):
                limit = float(s["limit_usd"])
            if ts in seen:
                c["skipped_existing"] += 1
                continue
            pct = s.get("account_pct")
            if pct is None and s.get("local_usd") is None:
                c["skipped_incomplete"] += 1   # nothing measured (e.g. account fetch failed before v0.1 wrote local)
                continue
            wins = []
            if pct is not None:
                wins.append(AccountWindow(ts=ts, window="week", used_pct=float(pct), resets_at=s.get("resets_at"),
                                          account=account, raw={"legacy": True, "surfaces": s.get("surfaces")}))
            if s.get("fable_pct") is not None:
                wins.append(AccountWindow(ts=ts, window="week_fable", used_pct=float(s["fable_pct"]),
                                          resets_at=s.get("resets_at"), account=account, raw={"legacy": True}))
            db.insert_account_windows(conn, wins)
            local_usd = float(s.get("local_usd") or 0.0)
            run_limit = float(s.get("limit_usd") or limit)
            local_pct = s.get("local_pct")
            if local_pct is None:
                local_pct = round(100 * local_usd / run_limit, 1)
            other = s.get("other_pct")
            if other is None and pct is not None:
                other = round(float(pct) - float(local_pct), 1)
            db.insert_poll_run(conn, PollRun(
                ts=ts, account=account, week_start=s.get("week_start"), resets_at=s.get("resets_at"),
                account_pct=None if pct is None else float(pct), local_usd=local_usd, limit_usd=run_limit,
                local_pct=float(local_pct), other_pct=other, by_device=by_device(s.get("local")),
                errors=list(s.get("errors") or [])))
            seen.add(ts)
            c["imported"] += 1
            c["account_windows"] += len(wins)
    return c
