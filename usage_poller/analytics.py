"""Forecasts, limit calibration, anomaly detection and alerts, all computed from poll_runs.

Every public function takes an optional keyword `now` (aware datetime) so tests can pin the clock.
Tunables live in an optional [analytics] table of the config (see config.example.toml):
  forecast_hours        6     pace is measured over this many recent hours
  calibrate_min_rise    3     account-% rise needed for one calibration stretch
  calibrate_weeks       8     only weeks that reset within this many weeks are used
  stale_device_hours    2     collected device not seen for longer -> anomaly
  drain_spike_points    10    account % rise within 1 h that counts as a spike
  early_reset_points    20    account % drop before resets_at that counts as an early reset
  anomaly_lookback_hours 24   anomalies newer than this are reported / alerted
"""
from __future__ import annotations

import datetime as dt
import statistics

from . import alerts as alerts_mod
from . import db

UTC = dt.timezone.utc
DEFAULTS = {"forecast_hours": 6.0, "calibrate_min_rise": 3.0, "calibrate_weeks": 8, "stale_device_hours": 2.0,
            "drain_spike_points": 10.0, "early_reset_points": 20.0, "anomaly_lookback_hours": 24.0}
DEVICE_STALE_MIN = 30          # status(): device "stale" flag
SAME_RESET_TOLERANCE = 3600    # resets_at values within this many seconds are the same week
MIN_CALIBRATION_N = 5          # store the estimate when at least this many stretches


# ---------- helpers ----------

def _opt(cfg, key):
    v = ((getattr(cfg, "raw", None) or {}).get("analytics") or {}).get(key, DEFAULTS[key])
    return type(DEFAULTS[key])(v)


def _now(now):
    return (now or dt.datetime.now(UTC)).astimezone(UTC)


def _iso(t: dt.datetime | None) -> str | None:
    return t.astimezone(UTC).isoformat(timespec="seconds") if t else None


def parse(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def same_reset(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return abs((parse(a) - parse(b)).total_seconds()) <= SAME_RESET_TOLERANCE


def _as_dict(r) -> dict:
    return r if isinstance(r, dict) else r.to_dict()


def _pct_runs(conn, account, since=None):
    return [r for r in db.poll_runs(conn, since=since, account=account) if r["account_pct"] is not None]


def current_week_runs(conn, account="default") -> list[dict]:
    """Poll runs (with an account %) of the week the latest such run belongs to, oldest first."""
    runs = _pct_runs(conn, account)
    if not runs:
        return []
    last = runs[-1]
    if not last["resets_at"]:
        return [last]
    out = []
    for r in reversed(runs):
        if not same_reset(r["resets_at"], last["resets_at"]):
            break
        out.append(r)
    return out[::-1]


def percentile(xs: list[float], p: float) -> float:
    """Linear-interpolated percentile, p in 0..100."""
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def theil_sen(points: list[tuple[float, float]]) -> float:
    slopes = [(y2 - y1) / (x2 - x1) for i, (x1, y1) in enumerate(points) for (x2, y2) in points[i + 1:] if x2 > x1]
    return statistics.median(slopes) if slopes else 0.0


# ---------- forecast ----------

def forecast(conn, cfg, account: str = "default", *, now: dt.datetime | None = None) -> dict:
    """When will the account hit 100% at the current pace? Returns {} if not enough data.

    The account % only moves in whole points, so raw consecutive slopes are mostly 0 with an
    occasional spike. We keep just the polls where a new value first appeared (the moments the
    real value crossed a step) plus the window's first and last polls, fit a Theil-Sen slope, then
    clamp it to what the observed change allows given +-1 point of rounding at each end.
    Without at least an hour of data in the window, we use the week-to-date average instead.
    """
    now = _now(now)
    runs = current_week_runs(conn, account)
    if not runs:
        return {}
    last = runs[-1]
    t_last, pct = parse(last["ts"]), float(last["account_pct"])
    resets = parse(last["resets_at"])
    hours = _opt(cfg, "forecast_hours")
    window = [r for r in runs if parse(r["ts"]) >= t_last - dt.timedelta(hours=hours)]
    span_h = (t_last - parse(window[0]["ts"])).total_seconds() / 3600
    pace = method = None
    basis = 0.0
    if len(window) >= 2 and span_h >= 1:
        pts, prev = [], None
        for r in window:
            if r["account_pct"] != prev:
                pts.append(r)
                prev = r["account_pct"]
        if pts[-1] is not window[-1]:
            pts.append(window[-1])
        t0 = parse(window[0]["ts"])
        xy = [((parse(r["ts"]) - t0).total_seconds() / 3600, float(r["account_pct"])) for r in pts]
        delta = pct - float(window[0]["account_pct"])
        lo, hi = max(0.0, delta - 1) / span_h, max(0.0, delta + 1) / span_h
        pace = min(max(theil_sen(xy), lo), hi)
        method, basis = "window", span_h
    elif resets:
        week_h = (t_last - (resets - dt.timedelta(days=7))).total_seconds() / 3600
        if week_h >= 0.5:
            pace, method, basis = max(0.0, pct) / week_h, "week_average", week_h
    if pace is None:
        return {}
    out = {"pace_pct_per_hour": round(pace, 3), "basis_hours": round(basis, 2), "method": method,
           "current_pct": pct, "as_of": last["ts"], "resets_at": last["resets_at"],
           "projected_pct_at_reset": pct, "hits_100_at": None, "hours_to_100": None}
    to_reset_h = max(0.0, (resets - t_last).total_seconds() / 3600) if resets else None
    if to_reset_h is not None:
        out["projected_pct_at_reset"] = round(pct + pace * to_reset_h, 1)
    if pct >= 100:
        hit = t_last
    elif pace > 0:
        hit = t_last + dt.timedelta(hours=(100 - pct) / pace)
        if resets and hit > resets:
            hit = None
    else:
        hit = None
    if hit:
        out["hits_100_at"] = _iso(hit)
        out["hours_to_100"] = round(max(0.0, (hit - now).total_seconds() / 3600), 2)
    return out


# ---------- calibration ----------

def calibration_stretches(runs: list[dict], min_rise: float = 3.0) -> list[dict]:
    """Walk each week; every time the account % has risen >= min_rise since the anchor poll,
    emit implied limit = Δlocal$ / (Δpct/100) and move the anchor."""
    out, anchor = [], None
    for r in runs:
        if r["account_pct"] is None:
            continue
        if anchor is None or not same_reset(anchor["resets_at"], r["resets_at"]) or r["account_pct"] < anchor["account_pct"]:
            anchor = r
            continue
        dp = r["account_pct"] - anchor["account_pct"]
        if dp >= min_rise:
            dl = r["local_usd"] - anchor["local_usd"]
            if dl > 0:
                out.append({"from": anchor["ts"], "to": r["ts"], "d_pct": dp, "d_usd": round(dl, 2),
                            "implied_limit_usd": round(dl / (dp / 100), 2)})
            anchor = r
    return out


def calibrate(conn, cfg, account: str = "default", *, now: dt.datetime | None = None, store: bool = True) -> dict:
    """Estimate the weekly $ limit from poll history. Returns {} if not enough data.

    Other devices also move the account %, so each implied limit is a lower bound on the truth:
    the estimate is the 90th percentile, not the median. With >= 5 stretches (and store=True)
    it is saved as setting "calibrated_limit_usd", which the poller uses when limit_usd = "auto".
    """
    now = _now(now)
    since = _iso(now - dt.timedelta(weeks=_opt(cfg, "calibrate_weeks") + 1))
    runs = [r for r in _pct_runs(conn, account, since=since) if r["resets_at"]]
    est = [s["implied_limit_usd"] for s in calibration_stretches(runs, _opt(cfg, "calibrate_min_rise"))]
    if not est:
        return {}
    n = len(est)
    p90, med = percentile(est, 90), statistics.median(est)
    confidence = "high" if n >= 15 else "medium" if n >= MIN_CALIBRATION_N else "low"
    if confidence != "low" and p90 > 2 * med:   # wide spread: other devices were busy, trust it less
        confidence = {"high": "medium", "medium": "low"}[confidence]
    stored = False
    if store and n >= MIN_CALIBRATION_N:
        db.set_setting(conn, "calibrated_limit_usd", round(p90, 2))
        stored = True
    return {"estimate_usd": round(p90, 2), "median_usd": round(med, 2), "min_usd": round(min(est), 2),
            "max_usd": round(max(est), 2), "n": n, "confidence": confidence, "stored": stored,
            "method": f"p90 of implied limits over stretches with >= {_opt(cfg, 'calibrate_min_rise'):g} pt rise"}


# ---------- anomalies ----------

def detect_anomalies(conn, cfg, account: str = "default", *, now: dt.datetime | None = None,
                     since: dt.datetime | None = None) -> list[dict]:
    """early_reset, drain_spike and stale_device anomalies with ts >= since (default: lookback hours)."""
    now = _now(now)
    since = since or now - dt.timedelta(hours=_opt(cfg, "anomaly_lookback_hours"))
    runs = _pct_runs(conn, account, since=_iso(since - dt.timedelta(hours=2)))
    out = []
    drop_pts, spike_pts = _opt(cfg, "early_reset_points"), _opt(cfg, "drain_spike_points")
    last_spike = None
    for i, b in enumerate(runs):
        tb = parse(b["ts"])
        if i:
            a = runs[i - 1]
            ra = parse(a["resets_at"])
            if ra and tb < ra - dt.timedelta(seconds=SAME_RESET_TOLERANCE):
                moved = b["resets_at"] and not same_reset(a["resets_at"], b["resets_at"])
                dropped = b["account_pct"] < a["account_pct"] - drop_pts
                if moved or dropped:
                    why = (f"dropped {a['account_pct']:.0f}% -> {b['account_pct']:.0f}%" if dropped else
                           f"{a['account_pct']:.0f}% -> {b['account_pct']:.0f}%")
                    if moved:
                        why += f", resets_at moved {a['resets_at']} -> {b['resets_at']}"
                    out.append({"kind": "early_reset", "ts": b["ts"],
                                "message": f"Weekly limit reset early ({why}), before the expected {a['resets_at']}"})
        # drain spike: compare with the oldest poll of the same week within the last hour
        base = None
        for a in runs[max(0, i - 500):i]:
            if tb - parse(a["ts"]) <= dt.timedelta(hours=1) and same_reset(a["resets_at"], b["resets_at"]):
                base = a
                break
        if base is not None:
            dp = b["account_pct"] - base["account_pct"]
            if dp >= spike_pts and (last_spike is None or tb - last_spike > dt.timedelta(hours=1)):
                implied = dp / 100 * (b["limit_usd"] or cfg.default_limit_usd)
                dl = b["local_usd"] - base["local_usd"]
                if dl < 0.25 * implied:
                    mins = (tb - parse(base["ts"])).total_seconds() / 60
                    out.append({"kind": "drain_spike", "ts": b["ts"],
                                "message": f"Account rose {dp:.0f} pts in {mins:.0f} min (~${implied:,.0f}) but local "
                                           f"usage only rose ${dl:,.2f}: another device or the web is draining the limit"})
                    last_spike = tb
    out = [x for x in out if parse(x["ts"]) >= since]
    stale_h = _opt(cfg, "stale_device_hours")
    for d in db.devices(conn):
        seen = parse(d["last_seen"])
        if d["kind"] == "collected" and seen and now - seen > dt.timedelta(hours=stale_h):
            h = (now - seen).total_seconds() / 3600
            out.append({"kind": "stale_device", "ts": _iso(now), "device": d["id"], "last_seen": d["last_seen"],
                        "message": f"Device {d['name']} ({d['id']}) not collected for {h:.1f} h"})
    return out


# ---------- alerts ----------

def _week_key(run: dict) -> str:
    r = parse(run.get("resets_at"))
    return r.strftime("%Y-%m-%dT%H") if r else "noweek"


def check_alerts(conn, cfg, runs=None, *, now: dt.datetime | None = None) -> list[str]:
    """Send notifications for thresholds crossed, forecast warnings and anomalies. Returns messages sent.

    Dedupe (table `alerts`): each threshold once per week (crossing several at once sends only the
    highest), the forecast warning once per week, each anomaly once. Also refreshes the calibrated
    limit, since this runs after every poll.
    """
    now = _now(now)
    if not runs:
        runs = [r for r in (db.latest_poll_run(conn, a.id) for a in cfg.accounts) if r]
    sent = []
    for run in map(_as_dict, runs):
        acc, pct = run["account"], run.get("account_pct")
        pending = []   # (kind, key, message)
        wk = _week_key(run)
        if pct is not None:
            crossed = [t for t in sorted(cfg.alerts.thresholds) if pct >= t]
            new = [t for t in crossed if not alerts_mod.already_sent(conn, acc, f"threshold:{wk}:{t:g}")]
            if new:
                for t in new[:-1]:   # lower thresholds crossed at the same time: mark, don't spam
                    alerts_mod.record(conn, acc, "threshold", f"threshold:{wk}:{t:g}", f"(covered by {new[-1]:g}%)")
                t = new[-1]
                pending.append(("threshold", f"threshold:{wk}:{t:g}",
                                f"[{acc}] Weekly usage at {pct:.0f}% (crossed {t:g}%)"))
            fc = forecast(conn, cfg, acc, now=now)
            if (fc.get("hours_to_100") is not None and pct < 100
                    and fc["hours_to_100"] <= cfg.alerts.forecast_warn_hours):
                when = parse(fc["hits_100_at"]).astimezone(cfg.tz)
                pending.append(("forecast", f"forecast:{wk}",
                                f"[{acc}] At this pace you'll hit 100% {when:%a %d %b %H:%M} "
                                f"(in {fc['hours_to_100']:.1f} h, now {pct:.0f}%)"))
        for an in detect_anomalies(conn, cfg, acc, now=now):
            ident = f"{an['device']}:{an['last_seen']}" if an["kind"] == "stale_device" else an["ts"]
            pending.append((an["kind"], f"anomaly:{an['kind']}:{ident}", f"[{acc}] {an['message']}"))
        for kind, key, msg in pending:
            if alerts_mod.already_sent(conn, acc, key):
                continue
            alerts_mod.send(cfg.alerts.notify, msg, account=acc, pct=pct)
            alerts_mod.record(conn, acc, kind, key, msg, ts=_iso(now))
            sent.append(msg)
        try:
            calibrate(conn, cfg, acc, now=now)
        except Exception:  # calibration is best-effort here
            pass
    return sent


# ---------- status / weeks / report ----------

def latest_windows(conn, account: str = "default") -> dict:
    rows = conn.execute(
        """SELECT w.window, w.used_pct, w.resets_at, w.ts FROM account_windows w
           JOIN (SELECT window, max(ts) mts FROM account_windows WHERE account=? GROUP BY window) m
             ON w.window = m.window AND w.ts = m.mts
           WHERE w.account=? ORDER BY w.window, w.id""", (account, account)).fetchall()
    return {r["window"]: {"used_pct": r["used_pct"], "resets_at": r["resets_at"], "ts": r["ts"]} for r in rows}


def limit_info(conn, cfg) -> tuple[float, str]:
    if cfg.limit_usd != "auto":
        return float(cfg.limit_usd), "config"
    est = db.get_setting(conn, "calibrated_limit_usd")
    return (float(est), "calibrated") if est else (float(cfg.default_limit_usd), "default")


def device_rows(conn, cfg, latest: dict | None, now: dt.datetime) -> list[dict]:
    week_usd: dict[str, float] = {}
    if latest:
        week_usd = dict(latest["by_device"])
        if latest.get("week_start"):
            since = parse(latest["week_start"]).astimezone(cfg.tz).date().isoformat()
            for k, v in db.usage_by_device_since(conn, since).items():
                week_usd[k] = round(v, 2)
    out, seen = [], set()
    for d in db.devices(conn):
        ls = parse(d["last_seen"])
        out.append({"id": d["id"], "name": d["name"], "kind": d["kind"], "last_seen": d["last_seen"],
                    "week_usd": round(week_usd.get(d["id"], 0.0), 2),
                    "stale": ls is None or now - ls > dt.timedelta(minutes=DEVICE_STALE_MIN)})
        seen.add(d["id"])
    configured = {d.id: d for d in cfg.devices}
    # Devices in the config that never reported, and ids only seen in usage rows (e.g. v0.1 imports).
    for k in sorted((set(configured) | set(week_usd)) - seen):
        c = configured.get(k)
        out.append({"id": k, "name": c.name if c else k,
                    "kind": ("pushed" if c.remote else "collected") if c else "unregistered",
                    "last_seen": None, "week_usd": round(week_usd.get(k, 0.0), 2), "stale": True})
    return out


def status(conn, cfg, account: str = "default", *, now: dt.datetime | None = None) -> dict:
    """Everything a dashboard or script needs about right now, as plain JSON-able data."""
    now = _now(now)
    latest = db.latest_poll_run(conn, account)
    limit, source = limit_info(conn, cfg)
    return {
        "account": account, "now": _iso(now), "latest": latest,
        "limit_usd": limit, "limit_source": source,
        "forecast": forecast(conn, cfg, account, now=now),
        "calibration": calibrate(conn, cfg, account, now=now, store=False),
        "windows": latest_windows(conn, account),
        "devices": device_rows(conn, cfg, latest, now),
        "anomalies": [{"kind": a["kind"], "ts": a["ts"], "message": a["message"]}
                      for a in detect_anomalies(conn, cfg, account, now=now)],
        "alerts": [{"ts": a["ts"], "message": a["message"]} for a in alerts_mod.recent(conn, account, 20)],
    }


def weeks(conn, cfg, account: str = "default", limit: int = 12) -> list[dict]:
    """One summary per weekly cycle (split on resets_at changes), newest first."""
    groups: list[list[dict]] = []
    for r in _pct_runs(conn, account):
        if not r["resets_at"]:
            continue
        if groups and same_reset(groups[-1][-1]["resets_at"], r["resets_at"]):
            groups[-1].append(r)
        else:
            groups.append([r])
    out = []
    for g in reversed(groups[-limit:] if limit else groups):
        last = g[-1]
        out.append({"week_start": last["week_start"], "resets_at": last["resets_at"],
                    "final_account_pct": last["account_pct"], "peak_account_pct": max(r["account_pct"] for r in g),
                    "local_usd": last["local_usd"], "local_pct": last["local_pct"], "other_pct": last["other_pct"],
                    "by_device": last["by_device"], "polls": len(g)})
    return out


def _fmt(ts: str | None, cfg) -> str:
    t = parse(ts)
    return t.astimezone(cfg.tz).strftime("%a %d %b %H:%M") if t else "?"


def report_text(conn, cfg, account: str = "default", *, now: dt.datetime | None = None) -> str:
    """Human-readable summary for `usage-poller report`."""
    now = _now(now)
    st = status(conn, cfg, account, now=now)
    r = st["latest"]
    if not r:
        return "No polls yet. Run: usage-poller poll"
    L = [f"[{account}] as of {_fmt(r['ts'], cfg)}" + (f", resets {_fmt(r['resets_at'], cfg)}" if r["resets_at"] else "")]
    acc = "?" if r["account_pct"] is None else f"{r['account_pct']:.0f}%"
    if r["account_pct"] is None:
        known = current_week_runs(conn, account)
        if known:
            acc += f" (last known {known[-1]['account_pct']:.0f}% at {_fmt(known[-1]['ts'], cfg)})"
    L.append(f"  Account (all devices + web): {acc}")
    L.append(f"  Known devices:               {r['local_pct']:.1f}%  (${r['local_usd']:,.2f} of ${r['limit_usd']:,.0f})")
    for d in sorted(st["devices"], key=lambda d: -d["week_usd"]):
        if d["week_usd"]:
            L.append(f"    {d['name']:<26} ${d['week_usd']:,.2f}" + ("  (stale)" if d["stale"] else ""))
    if r["other_pct"] is not None:
        L.append(f"  Other devices + web:         {r['other_pct']:.1f}%  (~${r['other_pct'] / 100 * r['limit_usd']:,.0f})")
    fc = st["forecast"]
    if fc:
        basis = (f"last {fc['basis_hours']:.1f} h" if fc["method"] == "window" else "week average")
        if fc["hits_100_at"]:
            line = f"at this pace you'll hit 100% {_fmt(fc['hits_100_at'], cfg)}"
        else:
            line = f"projected {fc['projected_pct_at_reset']:.0f}% at reset"
        L.append(f"  Forecast: {line} ({fc['pace_pct_per_hour']:.2f} pts/h, {basis})")
    cal = st["calibration"]
    lim = f"  Limit: ${st['limit_usd']:,.0f} ({st['limit_source']})"
    if cal:
        lim += (f"; estimate from {cal['n']} stretches ~${cal['estimate_usd']:,.0f} "
                f"(median ${cal['median_usd']:,.0f}, {cal['confidence']} confidence)")
    L.append(lim)
    # last 24 h, inside the same week
    if r["account_pct"] is not None:
        t = parse(r["ts"])
        same = [x for x in current_week_runs(conn, account) if parse(x["ts"]) >= t - dt.timedelta(hours=24)]
        if len(same) > 1:
            a = same[0]
            h = (t - parse(a["ts"])).total_seconds() / 3600
            oth = ("" if a["other_pct"] is None or r["other_pct"] is None
                   else f", other devices {r['other_pct'] - a['other_pct']:+.1f} pts")
            L.append(f"  Last {h:.1f} h: account {r['account_pct'] - a['account_pct']:+.0f} pts, "
                     f"known devices {r['local_usd'] - a['local_usd']:+,.2f} $" + oth)
    for an in st["anomalies"]:
        L.append(f"  ! {an['kind']}: {an['message']}")
    if r["errors"]:
        L.append("  Warnings: " + "; ".join(r["errors"]))
    return "\n".join(L)
