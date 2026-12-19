"""Account-wide limit windows (the numbers /usage shows), for the whole subscription.

Sources:
  hermes   run `hermes usage --json` (Hermes handles the OAuth token and its refresh)
  none     skip; the dashboard then shows local usage only
"""
from __future__ import annotations

import datetime as dt
import json

from .config import AccountCfg, expand
from .models import AccountWindow
from .sources.base import run

WINDOW_NAMES = {"current week": "week", "fable week": "week_fable", "opus week": "week_opus",
                "sonnet week": "week_sonnet", "current session": "five_hour", "5h": "five_hour"}


def fetch(acc: AccountCfg) -> list[AccountWindow]:
    if acc.source == "none":
        return []
    if acc.source == "hermes":
        return fetch_hermes(acc)
    raise ValueError(f"unknown account source {acc.source!r}")


def fetch_hermes(acc: AccountCfg) -> list[AccountWindow]:
    d = json.loads(run([expand(acc.options.get("hermes_bin", "~/.local/bin/hermes")), "usage", "--json"], timeout=60))
    if d.get("unavailable_reason"):
        raise RuntimeError(d["unavailable_reason"])
    ts = d.get("fetched_at") or dt.datetime.now(dt.timezone.utc).isoformat()
    out = []
    for w in d.get("windows", []):
        label = w["label"].strip().lower()
        out.append(AccountWindow(ts=ts, window=WINDOW_NAMES.get(label, label.replace(" ", "_")),
                                 used_pct=float(w["used_percent"]), resets_at=w.get("resets_at"),
                                 account=acc.id, raw={"details": d.get("details", []), "label": w["label"]}))
    return out
