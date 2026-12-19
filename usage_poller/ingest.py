"""The push format between a device (agent mode) and the hub. Both sides import this file.

Payload (JSON, POST /api/ingest, header `Authorization: Bearer <ingest_token>`):
{
  "version": 1,
  "device": {"id": "work-laptop", "name": "Work laptop", "meta": {...}},
  "usage_daily": [UsageDay.to_dict(), ...],        # this device's rows; upserted by (device, source, date)
  "account_windows": [AccountWindow.to_dict(), ...] # optional; only if this device polls an account
}
The hub forces every usage row's `device` to payload.device.id, so a device can't write another's rows.
"""
from __future__ import annotations

import datetime as dt

from . import db
from .models import AccountWindow, UsageDay

VERSION = 1


def build_payload(device_id: str, name: str, rows: list[UsageDay], windows: list[AccountWindow] | None = None,
                  meta: dict | None = None) -> dict:
    return {"version": VERSION, "device": {"id": device_id, "name": name, "meta": meta or {}},
            "usage_daily": [r.to_dict() for r in rows],
            "account_windows": [w.to_dict() for w in (windows or [])]}


def apply_payload(conn, payload: dict) -> dict:
    if payload.get("version") != VERSION:
        raise ValueError(f"unsupported payload version {payload.get('version')!r}")
    dev = payload["device"]
    dev_id = str(dev["id"]).strip()
    if not dev_id or len(dev_id) > 64:
        raise ValueError("bad device id")
    rows = []
    for r in payload.get("usage_daily", []):
        u = UsageDay.from_dict(r)
        u.device = dev_id
        dt.date.fromisoformat(u.date)  # validates
        rows.append(u)
    wins = [AccountWindow.from_dict(w) for w in payload.get("account_windows", [])]
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    db.upsert_device(conn, dev_id, str(dev.get("name") or dev_id), "pushed", dev.get("meta") or {}, seen_at=now)
    n = db.upsert_usage(conn, rows)
    db.insert_account_windows(conn, wins)
    return {"device": dev_id, "usage_rows": n, "account_windows": len(wins)}
