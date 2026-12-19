"""One poll: fetch account windows, collect every hub-collected device, store, conclude.

Collection window: every poll re-collects from the earlier of the week start and today - RECOLLECT_DAYS,
so logs that land late still reach usage_daily for the days just finished. The very first poll on an
empty DB also backfills BACKFILL_DAYS of history (settings key "backfilled_since"); `usage-poller
backfill` does the same on demand.
"""
from __future__ import annotations

import datetime as dt
import contextlib
import fcntl

from . import account, db, sources
from .config import Config
from .models import PollRun

FALLBACK_WEEK_DAYS = 7
RECOLLECT_DAYS = 2      # always re-collect at least this many days before today
BACKFILL_DAYS = 90      # default history for `backfill` and the first poll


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


def backfill(cfg: Config, conn, days: int = BACKFILL_DAYS, device_ids: list[str] | None = None,
             now: dt.datetime | None = None) -> dict:
    """Collect every hub-collected device (or just device_ids) since today - days and upsert.
    Records the earliest date covered as setting "backfilled_since". Returns a summary."""
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now.astimezone(cfg.tz).date() - dt.timedelta(days=int(days))).isoformat()
    unknown = [d for d in device_ids or [] if d not in {x.id for x in cfg.devices}]
    if unknown:
        raise ValueError(f"no device {', '.join(map(repr, unknown))} in config")
    before = conn.execute("SELECT count(*) FROM usage_daily").fetchone()[0]
    warns = collect_devices(cfg, conn, since, device_ids)
    after = conn.execute("SELECT count(*) FROM usage_daily").fetchone()[0]
    prev = db.get_setting(conn, "backfilled_since")
    if not device_ids and (prev is None or since < prev):
        db.set_setting(conn, "backfilled_since", since)
    devs = [d.id for d in cfg.devices if not d.remote and (not device_ids or d.id in device_ids)]
    return {"since": since, "devices": devs, "new_rows": after - before,
            "rows_since": conn.execute("SELECT count(*) FROM usage_daily WHERE date >= ?", (since,)).fetchone()[0],
            "warnings": warns}


def collect_since(cfg: Config, week_start: dt.datetime, now: dt.datetime) -> str:
    """Earlier of the week start's local date and today - RECOLLECT_DAYS."""
    week_date = week_start.astimezone(cfg.tz).date()
    recent = now.astimezone(cfg.tz).date() - dt.timedelta(days=RECOLLECT_DAYS)
    return min(week_date, recent).isoformat()


def poll(cfg: Config, conn=None, collect: bool = True) -> list[PollRun]:
    """One poll. Opens (and closes) its own connection if none is given; [] if another poll holds the lock."""
    with contextlib.ExitStack() as stack:
        if conn is None:
            conn = stack.enter_context(contextlib.closing(db.connect(cfg.db)))
        if cfg.db != ":memory:":
            lock = stack.enter_context(open(cfg.db + ".lock", "w"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return []
        return _poll_locked(cfg, conn, collect)


def _poll_locked(cfg: Config, conn, collect: bool) -> list[PollRun]:
    now = dt.datetime.now(dt.timezone.utc)
    pre_errors, backfilled = [], False
    if collect and db.get_setting(conn, "backfilled_since") is None and not db.has_usage(conn):
        pre_errors = backfill(cfg, conn, BACKFILL_DAYS, now=now)["warnings"]
        backfilled = True   # that run already covered this week
    runs = []
    for acc in cfg.accounts:
        errors = list(pre_errors) if acc is cfg.accounts[0] else []
        wins = []
        try:
            wins = account.fetch(acc, cfg)
            # A source that replays stored readings (statusline) returns the same ts until a newer
            # reading arrives: store each reading once.
            db.insert_new_account_windows(conn, wins)
        except Exception as e:
            errors.append(f"account {acc.id}: {e}")
        week = next((w for w in wins if w.window == "week"), None)
        start = week_start_from(week.resets_at if week else None, now)
        since_date = start.astimezone(cfg.tz).date().isoformat()
        if collect and not backfilled and acc is cfg.accounts[0]:
            errors += collect_devices(cfg, conn, collect_since(cfg, start, now))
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
