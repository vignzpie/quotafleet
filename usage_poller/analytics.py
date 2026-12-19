"""Forecasts, limit calibration and alerts. (Stub: implemented by the analytics work item.)"""
from __future__ import annotations


def forecast(conn, cfg, account: str = "default") -> dict:
    """When will the account hit 100% at the current pace? Returns {} if not enough data."""
    return {}


def calibrate(conn, cfg, account: str = "default") -> dict:
    """Estimate the weekly $ limit from poll history. Returns {} if not enough data."""
    return {}


def check_alerts(conn, cfg, runs) -> list[str]:
    """Send notifications for thresholds crossed / forecast warnings. Returns messages sent."""
    return []


def status(conn, cfg, account: str = "default") -> dict:
    """Everything a dashboard or script needs about right now, as plain JSON-able data."""
    from . import db
    return {"latest": db.latest_poll_run(conn, account)}


def report_text(conn, cfg, account: str = "default") -> str:
    """Human-readable summary for `usage-poller report`."""
    from . import db
    r = db.latest_poll_run(conn, account)
    return "No polls yet. Run: usage-poller poll" if not r else str(r)
