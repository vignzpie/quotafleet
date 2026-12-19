"""Shared fixtures: an in-memory config/DB and synthetic poll_runs."""
import datetime as dt

from usage_poller import config, db
from usage_poller.models import PollRun

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 14, 12, 0, tzinfo=UTC)        # some moment inside a week
RESET = dt.datetime(2026, 12, 17, 19, 0, tzinfo=UTC)     # that week's reset


def make_cfg(limit=1000, analytics=None, alerts=None, devices=None):
    data = {"hub": {"db": ":memory:", "timezone": "UTC", "limit_usd": limit}, "account": {"source": "none"},
            "devices": devices or [], "alerts": alerts or {"notify": []}}
    if analytics:
        data["analytics"] = analytics
    return config.load(data=data)


def add_run(conn, ts, pct, local=0.0, resets=RESET, limit=1000.0, by_device=None, account="default"):
    lp = round(100 * local / limit, 1)
    db.insert_poll_run(conn, PollRun(
        ts=ts.isoformat(timespec="seconds"), account=account,
        week_start=(resets - dt.timedelta(days=7)).isoformat() if resets else None,
        resets_at=resets.isoformat() if resets else None, account_pct=pct, local_usd=local, limit_usd=limit,
        local_pct=lp, other_pct=None if pct is None else round(pct - lp, 1),
        by_device=by_device if by_device is not None else {"mac": local}))


def series(conn, start, minutes, pcts, locals_=None, **kw):
    """One run every `minutes` starting at `start`, account % from pcts."""
    for i, p in enumerate(pcts):
        add_run(conn, start + dt.timedelta(minutes=minutes * i), p,
                locals_[i] if locals_ else 0.0, **kw)
    return start + dt.timedelta(minutes=minutes * (len(pcts) - 1))
