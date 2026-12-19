"""The push format between a device (agent mode) and the hub. Both sides import this file.

Payload (JSON, POST /api/ingest, header `Authorization: Bearer <ingest_token>`):
{
  "version": 1,
  "device": {"id": "work-laptop", "name": "Work laptop", "meta": {...}},
  "usage_daily": [UsageDay.to_dict(), ...],        # this device's rows; upserted by (device, source, date)
  "account_windows": [AccountWindow.to_dict(), ...] # optional; only if this device polls an account
}

Everything in a payload is untrusted. apply_payload validates it all before writing anything:
  - the hub forces every usage row's `device` to payload.device.id, so a row can't claim another device;
  - a push may not use the id of a device the hub collects itself ([[devices]] without remote = true),
    and with [hub.device_tokens] a device token may only push as its own device;
  - at most [hub] max_devices pushed devices are created (default 50), and a payload holds at most
    MAX_USAGE_ROWS rows and MAX_WINDOWS windows;
  - numbers must be finite, non-negative and below sane caps; dates must be real and near today;
    names are short printable strings;
  - account_windows are ignored unless [hub] accept_account_windows = true, and then only for
    accounts configured on the hub.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re

from . import db
from .models import AccountWindow, UsageDay

VERSION = 1

MAX_USAGE_ROWS = 5000          # ~35 days x many sources; a real agent sends a few hundred
MAX_WINDOWS = 200
MAX_MODELS = 100               # models per usage row
MAX_COST_USD = 1_000_000.0     # per device, source and day
MAX_TOKENS = 10 ** 13
MAX_SESSIONS = 1_000_000
MAX_PCT = 10_000.0             # used_pct can exceed 100 after a mid-week reset, but not absurdly
MAX_META_BYTES = 4096
MAX_RAW_BYTES = 8192
DEFAULT_MAX_DEVICES = 50
MIN_DATE = dt.date(2023, 1, 1)
FUTURE_SLACK = dt.timedelta(days=2)   # timezones: a device's "today" may be the hub's tomorrow

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,63}$")
WINDOW_RE = re.compile(r"^[a-z0-9_]{1,40}$")


class Rejected(ValueError):
    """The payload is well-formed but not allowed (HTTP 403 rather than 400)."""

    status = 403


def build_payload(device_id: str, name: str, rows: list[UsageDay], windows: list[AccountWindow] | None = None,
                  meta: dict | None = None) -> dict:
    return {"version": VERSION, "device": {"id": device_id, "name": name, "meta": meta or {}},
            "usage_daily": [r.to_dict() for r in rows],
            "account_windows": [w.to_dict() for w in (windows or [])]}


# ---------------------------------------------------------------- validation helpers

def _text(v, what: str, max_len: int = 64) -> str:
    if not isinstance(v, str):
        raise ValueError(f"{what} must be a string")
    v = v.strip()
    if not v or len(v) > max_len or not v.isprintable():
        raise ValueError(f"{what} must be 1-{max_len} printable characters")
    return v


def _number(v, what: str, hi: float, integer: bool = False) -> float | int:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{what} must be a number")
    if not math.isfinite(v) or v < 0 or v > hi:
        raise ValueError(f"{what} out of range")
    if integer:
        if isinstance(v, float) and not v.is_integer():
            raise ValueError(f"{what} must be an integer")
        return int(v)
    return float(v)


def _date(v, today: dt.date) -> str:
    if not isinstance(v, str) or len(v) != 10:
        raise ValueError("date must be YYYY-MM-DD")
    try:
        d = dt.date.fromisoformat(v)
    except ValueError:
        raise ValueError("date must be YYYY-MM-DD") from None
    if not MIN_DATE <= d <= today + FUTURE_SLACK:
        raise ValueError(f"date {v} out of range")
    return d.isoformat()


def _ts(v, what: str, now: dt.datetime, future: dt.timedelta) -> str:
    if not isinstance(v, str) or len(v) > 40:
        raise ValueError(f"{what} must be an ISO-8601 timestamp")
    try:
        t = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{what} must be an ISO-8601 timestamp") from None
    t = t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    if t.date() < MIN_DATE or t > now + future:
        raise ValueError(f"{what} out of range")
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _small_json(v, max_bytes: int):
    """A dict that serializes to at most max_bytes, else None (dropped, not an error)."""
    if not isinstance(v, dict):
        return None
    try:
        s = json.dumps(v, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return v if len(s) <= max_bytes else None


def _usage_row(r, dev_id: str, today: dt.date) -> UsageDay:
    if not isinstance(r, dict):
        raise ValueError("usage_daily rows must be objects")
    models = r.get("models") or {}
    if not isinstance(models, dict) or len(models) > MAX_MODELS:
        raise ValueError(f"models must be an object with at most {MAX_MODELS} entries")
    clean_models = {_text(k, "model name", 100): _number(v, "model cost", MAX_COST_USD) for k, v in models.items()}
    return UsageDay(device=dev_id, source=_text(r.get("source"), "source"), date=_date(r.get("date"), today),
                    cost_usd=_number(r.get("cost_usd"), "cost_usd", MAX_COST_USD),
                    tokens=_number(r.get("tokens", 0), "tokens", MAX_TOKENS, integer=True),
                    models=clean_models,
                    sessions=_number(r.get("sessions", 0), "sessions", MAX_SESSIONS, integer=True))


def _window(w, accounts: set[str] | None, now: dt.datetime) -> AccountWindow:
    if not isinstance(w, dict):
        raise ValueError("account_windows entries must be objects")
    acc = _text(w.get("account", "default"), "account")
    if accounts is not None and acc not in accounts:
        raise Rejected(f"account {acc!r} is not configured on the hub")
    name = w.get("window")
    if not isinstance(name, str) or not WINDOW_RE.match(name):
        raise ValueError("window must be a short lowercase name")
    resets = w.get("resets_at")
    return AccountWindow(ts=_ts(w.get("ts"), "ts", now, dt.timedelta(hours=1)), window=name,
                         used_pct=_number(w.get("used_pct"), "used_pct", MAX_PCT),
                         resets_at=None if resets is None else _ts(resets, "resets_at", now, dt.timedelta(days=60)),
                         account=acc, raw=_small_json(w.get("raw"), MAX_RAW_BYTES))


# ---------------------------------------------------------------- policy

def _hub(cfg) -> dict:
    return ((getattr(cfg, "raw", None) or {}).get("hub") or {}) if cfg is not None else {}


def max_devices(cfg) -> int:
    try:
        return max(0, int(_hub(cfg).get("max_devices", DEFAULT_MAX_DEVICES)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_DEVICES


def accept_account_windows(cfg) -> bool:
    return _hub(cfg).get("accept_account_windows") is True


def device_tokens(cfg) -> dict[str, str]:
    """[hub.device_tokens]: device id -> token that may push only as that device."""
    t = _hub(cfg).get("device_tokens") or {}
    return {str(k): str(v) for k, v in t.items() if v} if isinstance(t, dict) else {}


def _check_device(conn, cfg, dev_id: str, bound_device: str | None) -> None:
    if bound_device is not None and dev_id != bound_device:
        raise Rejected("this token may only push as its own device")
    if cfg is not None:
        for d in cfg.devices:
            if d.id == dev_id and not d.remote:
                raise Rejected(f"device {dev_id!r} is collected by the hub; only remote = true devices may push")
    row = conn.execute("SELECT kind FROM devices WHERE id=?", (dev_id,)).fetchone()
    if row is not None:
        if row["kind"] != "pushed" and not any(d.id == dev_id and d.remote for d in getattr(cfg, "devices", [])):
            raise Rejected(f"device {dev_id!r} is collected by the hub")
        return
    if any(d.id == dev_id for d in getattr(cfg, "devices", [])):
        return  # declared in the hub's config (remote = true): never counts against max_devices
    limit = max_devices(cfg)
    (n,) = conn.execute("SELECT count(*) FROM devices WHERE kind='pushed'").fetchone()
    if n >= limit:
        raise Rejected(f"too many pushed devices (max_devices = {limit}); raise [hub] max_devices to allow more")


def apply_payload(conn, payload: dict, cfg=None, bound_device: str | None = None,
                  now: dt.datetime | None = None) -> dict:
    """Validate a pushed payload and store it. Raises ValueError (bad payload) or Rejected (not allowed).

    cfg: the hub's Config (policy: collected devices, max_devices, accept_account_windows, accounts).
    bound_device: when the request was authenticated with a per-device token, that device's id."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    if payload.get("version") != VERSION or isinstance(payload.get("version"), bool):
        raise ValueError(f"unsupported payload version {str(payload.get('version'))[:20]!r}")
    dev = payload.get("device")
    if not isinstance(dev, dict):
        raise ValueError("device must be an object")
    dev_id = dev.get("id")
    if not isinstance(dev_id, str) or not DEVICE_ID_RE.match(dev_id):
        raise ValueError("bad device id (1-64 of A-Z a-z 0-9 . _ : @ -)")
    name = dev.get("name")
    name = _text(name, "device name", 100) if name not in (None, "") else dev_id
    meta = _small_json(dev.get("meta"), MAX_META_BYTES) or {}

    now = now or dt.datetime.now(dt.timezone.utc)
    usage = payload.get("usage_daily") or []
    wins_in = payload.get("account_windows") or []
    if not isinstance(usage, list) or not isinstance(wins_in, list):
        raise ValueError("usage_daily and account_windows must be lists")
    if len(usage) > MAX_USAGE_ROWS:
        raise ValueError(f"too many usage_daily rows (max {MAX_USAGE_ROWS})")
    if len(wins_in) > MAX_WINDOWS:
        raise ValueError(f"too many account_windows (max {MAX_WINDOWS})")
    rows = [_usage_row(r, dev_id, now.date()) for r in usage]

    wins: list[AccountWindow] = []
    ignored = 0
    if wins_in and not accept_account_windows(cfg) and cfg is not None:
        ignored = len(wins_in)
    elif wins_in:
        accounts = {a.id for a in cfg.accounts} if cfg is not None else None
        wins = [_window(w, accounts, now) for w in wins_in]

    _check_device(conn, cfg, dev_id, bound_device)
    db.upsert_device(conn, dev_id, name, "pushed", meta, seen_at=now.isoformat(timespec="seconds"))
    n = db.upsert_usage(conn, rows)
    db.insert_account_windows(conn, wins)
    out = {"device": dev_id, "usage_rows": n, "account_windows": len(wins)}
    if ignored:
        out["account_windows_ignored"] = ignored
        out["note"] = "account_windows ignored: the hub has [hub] accept_account_windows = false"
    return out
