"""One poll: fetch account windows, collect every hub-collected device, store, conclude."""
from __future__ import annotations

import datetime as dt
import fcntl
import os

from . import account, db, sources
from .config import Config
from .models import PollRun

FALLBACK_WEEK_DAYS = 7


def week_start_from(resets_at: str | None, now: dt.datetime) -> dt.datetime:
    if resets_at:
        return dt.datetime.fromisoformat(resets_at) - dt.timedelta(days=7)
    return now - dt.timedelta(days=FALLBACK_WEEK_DAYS)


def effective_limit(cfg: Config, conn) -> float:
    if cfg.limit_usd == "auto":
        est = db.get_setting(conn, "calibrated_limit_usd")
        return float(est) if est else cfg.default_limit_usd
    return float(cfg.limit_usd)


def collect_devices(cfg: Config, conn, since_date: str, device_ids: list[str] | None = None) -> list[str]:
    """Run every source of every non-remote device (or just device_ids); upsert; return warnings."""
    warns = []
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for dev in cfg.devices:
        if dev.remote or (device_ids and dev.id not in device_ids):
            continue
        ok = False
        for scfg in dev.sources:
            try:
                rows, w = sources.make(dev, scfg, cfg).collect(since_date)
                db.upsert_usage(conn, rows)
                warns += w
                ok = True
            except Exception as e:
                warns.append(f"{dev.id}/{scfg.type}: {e}")
        db.upsert_device(conn, dev.id, dev.name, "collected", {"sources": [s.type for s in dev.sources]},
                         seen_at=now if ok else None)
    return warns


def poll(cfg: Config, conn=None, collect: bool = True) -> list[PollRun]:
    conn = conn or db.connect(cfg.db)
    lock_path = cfg.db + ".lock" if cfg.db != ":memory:" else None
    lock = open(lock_path, "w") if lock_path else None
    if lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
    now = dt.datetime.now(dt.timezone.utc)
    runs = []
    for acc in cfg.accounts:
        errors = []
        wins = []
        try:
            wins = account.fetch(acc, cfg)
            db.insert_account_windows(conn, wins)
        except Exception as e:
            errors.append(f"account {acc.id}: {e}")
        week = next((w for w in wins if w.window == "week"), None)
        start = week_start_from(week.resets_at if week else None, now)
        since_date = start.astimezone(cfg.tz).date().isoformat()
        if collect and acc is cfg.accounts[0]:
            errors += collect_devices(cfg, conn, since_date)
        by_dev = {k: round(v, 2) for k, v in db.usage_by_device_since(conn, since_date).items()}
        local = round(sum(by_dev.values()), 2)
        limit = effective_limit(cfg, conn)
        local_pct = round(100 * local / limit, 1)
        run = PollRun(ts=now.isoformat(timespec="seconds"), account=acc.id, week_start=start.isoformat(),
                      resets_at=week.resets_at if week else None, account_pct=week.used_pct if week else None,
                      local_usd=local, limit_usd=limit, local_pct=local_pct,
                      other_pct=round(week.used_pct - local_pct, 1) if week else None,
                      by_device=by_dev, errors=errors)
        db.insert_poll_run(conn, run)
        runs.append(run)
    return runs
