"""Forecasts, limit calibration, anomaly detection, alerts, headroom and weekly history, computed
from poll_runs (plus usage_daily for weeks before polling started).

snapshot() is the one source of "right now" numbers: the newest account % (with its age), live
local $ from usage_daily for the current week, and other devices + web recomputed from those two.
status(), report_text() and the statusline all read it, so a headline and its parts always agree.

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
import functools
import statistics

from . import alerts as alerts_mod
from . import db

UTC = dt.timezone.utc
DEFAULTS = {"forecast_hours": 6.0, "calibrate_min_rise": 3.0, "calibrate_weeks": 8, "stale_device_hours": 2.0,
            "drain_spike_points": 10.0, "early_reset_points": 20.0, "anomaly_lookback_hours": 24.0}
DEVICE_STALE_MIN = 30          # status(): device "stale" flag
SAME_RESET_TOLERANCE = 3600    # resets_at values within this many seconds are the same week
MIN_CALIBRATION_N = 5          # store the estimate when at least this many stretches
FORECAST_FULL_STEPS = 4        # this many step changes in the window make the recent slope fully trusted
HIGH_CONFIDENCE_N = 10         # "high" confidence needs at least this many stretches
WEEK_END_SLACK = dt.timedelta(hours=3)     # a week "finished" if its last poll is this close to the reset
WEEK_START_SLACK = dt.timedelta(hours=6)   # polls from this close to the week start cover the whole week
WEEK_MIN_PCT = 5.0             # whole-week stretches need at least this much account % gain
LIMIT_SANITY_FACTOR = 3.0      # estimates above this x default_limit_usd are flagged, not stored
LIMIT_CHANGE_RATIO = 0.30      # limit_changed: consecutive weekly estimates differ by more than this


# ---------- helpers ----------

def _opt(cfg, key):
    v = ((getattr(cfg, "raw", None) or {}).get("analytics") or {}).get(key, DEFAULTS[key])
    return type(DEFAULTS[key])(v)


def _now(now):
    return (now or dt.datetime.now(UTC)).astimezone(UTC)


def _iso(t: dt.datetime | None) -> str | None:
    return t.astimezone(UTC).isoformat(timespec="seconds") if t else None


@functools.lru_cache(maxsize=8192)
def parse(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def same_reset(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    return abs((parse(a) - parse(b)).total_seconds()) <= SAME_RESET_TOLERANCE


def _as_dict(r) -> dict:
    return r if isinstance(r, dict) else r.to_dict()


def _pct_runs(conn, account, since=None, light=False):
    return db.pct_runs(conn, account, since=since, light=light)


def current_week_runs(conn, account="default") -> list[dict]:
    """Poll runs (with an account %) of the week the latest such run belongs to, oldest first.
    Only reads from a day before that week's start, so it stays fast on a long history."""
    last = db.latest_pct_run(conn, account)
    if last is None:
        return []
    if not last["resets_at"]:
        return [last]
    runs = _pct_runs(conn, account, since=_iso(parse(last["resets_at"]) - dt.timedelta(days=8)), light=True)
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

def _step_points(window: list[dict], t0: dt.datetime) -> list[tuple[float, float]]:
    """(hours since t0, new value) at every step change, placed midway between the last poll at the
    old value and the first poll at the new one: the best estimate of when the true value crossed."""
    out = []
    for a, b in zip(window, window[1:]):
        if b["account_pct"] != a["account_pct"]:
            ta, tb = parse(a["ts"]), parse(b["ts"])
            out.append((((ta - t0) + (tb - ta) / 2).total_seconds() / 3600, float(b["account_pct"])))
    return out


def forecast(conn, cfg, account: str = "default", *, now: dt.datetime | None = None) -> dict:
    """When will the account hit 100% at the current pace? Returns {} if not enough data.

    Recent slope: the account % only moves in whole points, so we fit a Theil-Sen slope through the
    step changes of the last `forecast_hours` (each placed at the midpoint between the polls around
    it), then clamp it to what the observed change allows given +-1 point of rounding at each end.
    With fewer than 2 steps the slope is just change / span.
    Week average: current % / hours since the week started.
    pace = w * recent + (1 - w) * week average, where w measures how much recent data there is:
    max(hours of recent data / forecast_hours, step changes seen / FORECAST_FULL_STEPS), capped at 1.
    method is "window" (w = 1), "blend" or "week_average" (no usable recent data: < 1 h).
    Band: pace_low/pace_high span the rounding bounds of both slopes and the week average, so
    projected_low/high read as "if you slow back down to your weekly average" / "if the recent
    pace keeps up (at the top of its rounding range)".
    """
    now = _now(now)
    runs = current_week_runs(conn, account)
    if not runs:
        return {}
    last = runs[-1]
    t_last, pct = parse(last["ts"]), float(last["account_pct"])
    resets = parse(last["resets_at"])
    hours = _opt(cfg, "forecast_hours")
    avg = avg_lo = avg_hi = None
    week_h = (t_last - (resets - dt.timedelta(days=7))).total_seconds() / 3600 if resets else 0.0
    if week_h >= 0.5:
        avg, avg_lo, avg_hi = max(0.0, pct) / week_h, max(0.0, pct - 1) / week_h, (max(0.0, pct) + 1) / week_h
    window = [r for r in runs if parse(r["ts"]) >= t_last - dt.timedelta(hours=hours)]
    t0 = parse(window[0]["ts"])
    span_h = (t_last - t0).total_seconds() / 3600
    recent, n_steps = None, 0
    if len(window) >= 2 and span_h >= 1:
        delta = pct - float(window[0]["account_pct"])
        lo, hi = max(0.0, delta - 1) / span_h, max(0.0, delta + 1) / span_h
        steps = _step_points(window, t0)
        n_steps = len(steps)
        raw = theil_sen(steps) if len(steps) >= 2 else delta / span_h
        recent = min(max(raw, lo), hi)
    if recent is None and avg is None:
        return {}
    if recent is None:
        w, pace, method, basis = 0.0, avg, "week_average", week_h
        p_lo, p_hi = avg_lo, avg_hi
    else:
        w = min(1.0, max(span_h / hours, n_steps / FORECAST_FULL_STEPS)) if avg is not None else 1.0
        b_avg, b_lo, b_hi = (avg, avg_lo, avg_hi) if avg is not None else (recent, lo, hi)
        pace = w * recent + (1 - w) * b_avg
        method, basis = ("window" if w >= 1 else "blend"), span_h
        p_lo = min(pace, w * lo + (1 - w) * b_lo, b_avg)
        p_hi = max(pace, w * hi + (1 - w) * b_hi, b_avg)
    p_lo = max(0.0, p_lo)
    out = {"pace_pct_per_hour": round(pace, 3), "basis_hours": round(basis, 2), "method": method,
           "current_pct": pct, "as_of": last["ts"], "resets_at": last["resets_at"],
           "projected_pct_at_reset": pct, "hits_100_at": None, "hours_to_100": None,
           "projected_low": pct, "projected_high": pct,
           "pace_low_pct_per_hour": round(p_lo, 3), "pace_high_pct_per_hour": round(p_hi, 3),
           "recent_pace_pct_per_hour": None if recent is None else round(recent, 3),
           "week_avg_pace_pct_per_hour": None if avg is None else round(avg, 3),
           "recent_weight": round(w, 2)}
    to_reset_h = max(0.0, (resets - t_last).total_seconds() / 3600) if resets else None
    if to_reset_h is not None:
        out["projected_pct_at_reset"] = round(pct + pace * to_reset_h, 1)
        out["projected_low"] = round(pct + p_lo * to_reset_h, 1)
        out["projected_high"] = round(pct + p_hi * to_reset_h, 1)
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


def _week_groups(runs: list[dict]) -> list[list[dict]]:
    """Consecutive runs with the same resets_at, oldest group first."""
    groups: list[list[dict]] = []
    for r in runs:
        if not r["resets_at"]:
            continue
        if groups and same_reset(groups[-1][-1]["resets_at"], r["resets_at"]):
            groups[-1].append(r)
        else:
            groups.append([r])
    return groups


def week_stretch(conn, cfg, group: list[dict], now: dt.datetime, min_rise: float = 3.0) -> dict | None:
    """One calibration stretch for a whole finished week: the week's local $ vs its account % gain.

    Finished = the week's reset has passed and the last poll is within WEEK_END_SLACK of it (so the
    final % is known; an early reset ends the group sooner and is skipped). If polling covered the
    week from its start, the week's usage_daily total is compared with the final %; the stretch is
    then also a hard lower bound on the limit (lower_bound_usd): known devices alone used that much
    $ for at most final% of the limit. Otherwise first->last poll deltas are used."""
    first, last = group[0], group[-1]
    resets = parse(last["resets_at"])
    if resets > now or parse(last["ts"]) < resets - WEEK_END_SLACK:
        return None
    start = resets - dt.timedelta(days=7)
    full = parse(first["ts"]) - start <= WEEK_START_SLACK
    if full:
        d_usd = db.usage_total_since(conn, start.astimezone(cfg.tz).date().isoformat(),
                                     until_date=resets.astimezone(cfg.tz).date().isoformat()) or last["local_usd"]
        d_pct = float(last["account_pct"])
    else:
        d_usd = last["local_usd"] - first["local_usd"]
        d_pct = float(last["account_pct"]) - float(first["account_pct"])
    if d_pct < max(min_rise, WEEK_MIN_PCT) or d_usd <= 0:
        return None
    implied = round(d_usd / (d_pct / 100), 2)
    return {"from": first["ts"], "to": last["ts"], "d_pct": d_pct, "d_usd": round(d_usd, 2),
            "implied_limit_usd": implied, "kind": "week", "resets_at": last["resets_at"],
            "lower_bound_usd": implied if full else None}


def _confidence(n: int, p90: float, med: float) -> str:
    """high needs >= HIGH_CONFIDENCE_N stretches that agree (p90 within 1.5x the median)."""
    if n >= HIGH_CONFIDENCE_N and p90 <= 1.5 * med:
        return "high"
    if n >= MIN_CALIBRATION_N and p90 <= 2 * med:
        return "medium"
    return "low"


def weekly_estimates(conn, cfg, runs: list[dict], now: dt.datetime, min_rise: float = 3.0) -> list[dict]:
    """Per-week limit estimates (p90 of that week's stretches, plus its whole-week stretch), oldest first.
    confident_at: ts of the stretch that brought the week to HIGH_CONFIDENCE_N (None before)."""
    out = []
    for g in _week_groups(runs):
        st = calibration_stretches(g, min_rise)
        ws = week_stretch(conn, cfg, g, now, min_rise)
        if ws:
            st.append(ws)
        if not st:
            continue
        est = [x["implied_limit_usd"] for x in st]
        p90, med = percentile(est, 90), statistics.median(est)
        tos = sorted(x["to"] for x in st)
        out.append({"week_start": g[-1]["week_start"], "resets_at": g[-1]["resets_at"], "n": len(st),
                    "estimate_usd": round(p90, 2), "median_usd": round(med, 2),
                    "confidence": _confidence(len(st), p90, med),
                    "confident_at": tos[HIGH_CONFIDENCE_N - 1] if len(tos) >= HIGH_CONFIDENCE_N else None})
    return out


def calibrate(conn, cfg, account: str = "default", *, now: dt.datetime | None = None, store: bool = True) -> dict:
    """Estimate the weekly $ limit from poll history. Returns {} if not enough data.

    Good stretches: every rise of >= calibrate_min_rise points within a week (calibration_stretches)
    plus one per finished week (week_stretch). Other devices also move the account %, so each
    implied limit is a lower bound on the truth: the estimate is the 90th percentile, not the median.

    Guards (listed in "flags"):
      raised_to_lower_bound  the p90 was below the largest whole-week local $ / (final% / 100),
                             which is physically impossible, so the estimate is raised to it
      above_3x_default       the estimate is > 3x [hub] default_limit_usd: implausible, never stored
    With >= 5 stretches, no above_3x_default flag (and store=True) it is saved as setting
    "calibrated_limit_usd", which the poller uses when limit_usd = "auto".
    """
    now = _now(now)
    min_rise = _opt(cfg, "calibrate_min_rise")
    since = _iso(now - dt.timedelta(weeks=_opt(cfg, "calibrate_weeks") + 1))
    runs = [r for r in _pct_runs(conn, account, since=since, light=True) if r["resets_at"]]
    stretches = calibration_stretches(runs, min_rise)
    weekly = [w for w in (week_stretch(conn, cfg, g, now, min_rise) for g in _week_groups(runs)) if w]
    est = [s["implied_limit_usd"] for s in stretches + weekly]
    if not est:
        return {}
    n = len(est)
    p90, med = percentile(est, 90), statistics.median(est)
    confidence = _confidence(n, p90, med)
    bounds = [w["lower_bound_usd"] for w in weekly if w["lower_bound_usd"]]
    floor = max(bounds) if bounds else None
    estimate, flags = p90, []
    if floor is not None and estimate < floor:
        estimate = floor
        flags.append("raised_to_lower_bound")
    if estimate > LIMIT_SANITY_FACTOR * cfg.default_limit_usd:
        flags.append("above_3x_default")
        confidence = "low"
    stored = False
    if store and n >= MIN_CALIBRATION_N and "above_3x_default" not in flags:
        db.set_setting(conn, "calibrated_limit_usd", round(estimate, 2))
        stored = True
    return {"estimate_usd": round(estimate, 2), "p90_usd": round(p90, 2), "median_usd": round(med, 2),
            "min_usd": round(min(est), 2), "max_usd": round(max(est), 2), "n": n,
            "n_stretches": len(stretches), "n_weeks": len(weekly),
            "lower_bound_usd": None if floor is None else round(floor, 2), "flags": flags,
            "confidence": confidence, "stored": stored,
            "weekly": weekly_estimates(conn, cfg, runs, now, min_rise)[-4:],
            "method": f"p90 of implied limits over stretches with >= {min_rise:g} pt rise and finished weeks"}


# ---------- anomalies ----------

def limit_changes(conn, cfg, account: str = "default", *, now: dt.datetime | None = None) -> list[dict]:
    """limit_changed anomalies: two consecutive weeks whose limit estimates both have high confidence
    and differ by more than LIMIT_CHANGE_RATIO. ts = when the newer week's estimate became confident."""
    now = _now(now)
    runs = [r for r in _pct_runs(conn, account, since=_iso(now - dt.timedelta(days=15)), light=True)
            if r["resets_at"]]
    ws = weekly_estimates(conn, cfg, runs, now, _opt(cfg, "calibrate_min_rise"))
    out = []
    for a, b in zip(ws, ws[1:]):
        if a["confidence"] != "high" or b["confidence"] != "high" or not b["confident_at"]:
            continue
        ratio = b["estimate_usd"] / a["estimate_usd"]
        if abs(ratio - 1) > LIMIT_CHANGE_RATIO:
            word = "lower" if ratio < 1 else "higher"
            out.append({"kind": "limit_changed", "ts": b["confident_at"], "previous_usd": a["estimate_usd"],
                        "estimate_usd": b["estimate_usd"], "ratio": round(ratio, 3),
                        "message": f"Your weekly limit looks ~{abs(ratio - 1) * 100:.0f}% {word} than last week "
                                   f"(~${b['estimate_usd']:,.0f} vs ~${a['estimate_usd']:,.0f})"})
    return out


def detect_anomalies(conn, cfg, account: str = "default", *, now: dt.datetime | None = None,
                     since: dt.datetime | None = None) -> list[dict]:
    """early_reset, drain_spike, limit_changed and stale_device anomalies with ts >= since
    (default: lookback hours)."""
    now = _now(now)
    since = since or now - dt.timedelta(hours=_opt(cfg, "anomaly_lookback_hours"))
    runs = _pct_runs(conn, account, since=_iso(since - dt.timedelta(hours=2)), light=True)
    ts = [parse(r["ts"]) for r in runs]
    out = []
    drop_pts, spike_pts = _opt(cfg, "early_reset_points"), _opt(cfg, "drain_spike_points")
    last_spike = None
    j = 0   # oldest run within the last hour of runs[i]
    for i, b in enumerate(runs):
        tb = ts[i]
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
        while tb - ts[j] > dt.timedelta(hours=1):
            j += 1
        base = next((a for a in runs[j:i] if same_reset(a["resets_at"], b["resets_at"])), None)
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
    out += limit_changes(conn, cfg, account, now=now)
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


COOLDOWN_KINDS = {"forecast", "early_reset", "drain_spike", "stale_device", "limit_changed"}
HELD_SETTING = "alerts_held"


def _alert_opt(cfg, key, default):
    return ((getattr(cfg, "raw", None) or {}).get("alerts") or {}).get(key, default)


def parse_quiet_hours(spec: str | None) -> tuple[dt.time, dt.time] | None:
    """"23:00-08:00" -> (23:00, 08:00); None/"" -> None. Raises ValueError on a bad spec."""
    if not spec:
        return None
    a, sep, b = str(spec).partition("-")
    if not sep:
        raise ValueError(f"quiet_hours must look like '23:00-08:00', got {spec!r}")
    return dt.time.fromisoformat(a.strip().zfill(5)), dt.time.fromisoformat(b.strip().zfill(5))


def in_quiet_hours(cfg, now: dt.datetime) -> bool:
    q = parse_quiet_hours(_alert_opt(cfg, "quiet_hours", None))
    if not q or q[0] == q[1]:
        return False
    t = now.astimezone(cfg.tz).time()
    start, end = q
    return start <= t < end if start < end else (t >= start or t < end)


def _max_sent_threshold(conn, acc: str, wk: str) -> float | None:
    vals = []
    for (k,) in conn.execute("SELECT key FROM alerts WHERE account=? AND key LIKE ?", (acc, f"threshold:{wk}:%")):
        try:
            vals.append(float(k.rsplit(":", 1)[1]))
        except ValueError:
            pass
    return max(vals) if vals else None


def _in_cooldown(conn, acc: str, kind: str, now: dt.datetime, minutes: float) -> bool:
    if minutes <= 0:
        return False
    return conn.execute("SELECT 1 FROM alerts WHERE account=? AND kind=? AND ts > ? LIMIT 1",
                        (acc, kind, _iso(now - dt.timedelta(minutes=minutes)))).fetchone() is not None


def _reset_summary(conn, run: dict) -> tuple[str, str] | None:
    """(key, message) summing up the previous week, if `run` is the first poll of a new week."""
    acc, resets = run["account"], run.get("resets_at")
    if run.get("account_pct") is None or not resets:
        return None
    prev = conn.execute(
        """SELECT * FROM poll_runs WHERE account=? AND ts < ? AND account_pct IS NOT NULL AND resets_at IS NOT NULL
           ORDER BY ts DESC LIMIT 1""", (acc, run["ts"])).fetchone()
    if prev is None or same_reset(prev["resets_at"], resets) or parse(prev["resets_at"]) > parse(run["ts"]):
        return None   # same week, or the previous week hasn't ended (early reset: anomaly alert covers it)
    known = f"{prev['local_pct']:.0f}%"
    other = "?" if prev["other_pct"] is None else f"{max(0.0, prev['other_pct']):.0f}%"
    return (f"reset_summary:{_week_key(dict(prev))}",
            f"[{acc}] Last week: {prev['account_pct']:.0f}% (known {known}, other {other})")


def _flush_held(conn, cfg) -> str | None:
    held = db.get_setting(conn, HELD_SETTING) or []
    if not held:
        return None
    if len(held) == 1:
        text = held[0]["message"]
    else:
        text = f"{len(held)} alerts held during quiet hours:\n" + "\n".join(f"- {h['message']}" for h in held)
    pcts = [h["pct"] for h in held if h.get("pct") is not None]
    accs = {h["account"] for h in held}
    alerts_mod.send(cfg.alerts.notify, text, account=accs.pop() if len(accs) == 1 else "all",
                    pct=max(pcts) if pcts else None)
    db.set_setting(conn, HELD_SETTING, [])
    return text


def check_alerts(conn, cfg, runs=None, *, now: dt.datetime | None = None) -> list[str]:
    """Send notifications for thresholds crossed, forecast warnings, anomalies and the weekly reset
    summary. Returns the texts actually sent (a held-alerts summary counts as one).

    Dedupe (table `alerts`): a threshold alerts when it is higher than any already sent this week
    (crossing several at once sends one message naming the highest), the forecast warning once per
    week, each anomaly once, the reset summary once per week.
    [alerts] min_interval_minutes: per-kind cooldown for forecast and anomaly alerts; one that falls
    inside it is deferred (not logged), so it goes out on a later poll if it still applies.
    [alerts] quiet_hours: alerts are logged but held (setting "alerts_held") and sent as one summary
    on the first check after quiet hours end. Thresholds >= 100% are sent anyway.
    Also refreshes the calibrated limit, since this runs after every poll.
    """
    now = _now(now)
    if not runs:
        runs = [r for r in (db.latest_poll_run(conn, a.id) for a in cfg.accounts) if r]
    quiet = in_quiet_hours(cfg, now)
    cooldown = float(_alert_opt(cfg, "min_interval_minutes", 60))
    sent = []
    if not quiet:
        flushed = _flush_held(conn, cfg)
        if flushed:
            sent.append(flushed)
    for run in map(_as_dict, runs):
        acc, pct = run["account"], run.get("account_pct")
        pending = []   # (kind, key, message, urgent)
        wk = _week_key(run)
        if pct is not None:
            summary = _reset_summary(conn, run)
            if summary:
                pending.append(("reset_summary", *summary, False))
            crossed = [t for t in sorted(cfg.alerts.thresholds) if pct >= t]
            top = _max_sent_threshold(conn, acc, wk)
            if crossed and (top is None or crossed[-1] > top):
                t = crossed[-1]
                pending.append(("threshold", f"threshold:{wk}:{t:g}",
                                f"[{acc}] Weekly usage at {pct:.0f}% (crossed {t:g}%)", t >= 100))
            fc = forecast(conn, cfg, acc, now=now)
            if (fc.get("hours_to_100") is not None and pct < 100
                    and fc["hours_to_100"] <= cfg.alerts.forecast_warn_hours):
                when = parse(fc["hits_100_at"]).astimezone(cfg.tz)
                pending.append(("forecast", f"forecast:{wk}",
                                f"[{acc}] At this pace you'll hit 100% {when:%a %d %b %H:%M} "
                                f"(in {fc['hours_to_100']:.1f} h, now {pct:.0f}%)", False))
        for an in detect_anomalies(conn, cfg, acc, now=now):
            ident = f"{an['device']}:{an['last_seen']}" if an["kind"] == "stale_device" else an["ts"]
            pending.append((an["kind"], f"anomaly:{an['kind']}:{ident}", f"[{acc}] {an['message']}", False))
        for kind, key, msg, urgent in pending:
            if alerts_mod.already_sent(conn, acc, key):
                continue
            if kind in COOLDOWN_KINDS and _in_cooldown(conn, acc, kind, now, cooldown):
                continue
            alerts_mod.record(conn, acc, kind, key, msg, ts=_iso(now))
            if quiet and not urgent:
                held = db.get_setting(conn, HELD_SETTING) or []
                db.set_setting(conn, HELD_SETTING, held + [{"account": acc, "message": msg, "pct": pct,
                                                             "ts": _iso(now)}])
                continue
            alerts_mod.send(cfg.alerts.notify, msg, account=acc, pct=pct)
            sent.append(msg)
        try:
            calibrate(conn, cfg, acc, now=now)
        except Exception:  # calibration is best-effort here
            pass
    return sent


def recent_alerts(conn, account: str = "default", limit: int = 20) -> list[dict]:
    """Alerts for display, without legacy "(covered by ...)" placeholders."""
    rows = conn.execute(
        """SELECT ts, kind, message FROM alerts WHERE account=? AND message NOT LIKE '(covered by %'
           ORDER BY ts DESC, id DESC LIMIT ?""", (account, limit))
    return [dict(r) for r in rows]


# ---------- status / weeks / report ----------

def latest_windows(conn, account: str = "default") -> dict:
    return db.latest_windows(conn, account)


def limit_info(conn, cfg) -> tuple[float, str]:
    if cfg.limit_usd != "auto":
        return float(cfg.limit_usd), "config"
    est = db.get_setting(conn, "calibrated_limit_usd")
    return (float(est), "calibrated") if est else (float(cfg.default_limit_usd), "default")


def _account_reading(conn, account: str) -> dict | None:
    """Newest weekly account reading {used_pct, resets_at, ts, source}, from account_windows ("window")
    or poll_runs ("poll"), whichever is newer (a window wins a tie)."""
    cands = []
    w = db.latest_windows(conn, account).get("week")
    if w:
        cands.append({**w, "source": "window"})
    r = db.latest_pct_run(conn, account)
    if r:
        cands.append({"used_pct": r["account_pct"], "resets_at": r["resets_at"], "ts": r["ts"], "source": "poll"})
    return max(cands, key=lambda x: parse(x["ts"])) if cands else None


def current_week(conn, cfg, account: str = "default", *, now: dt.datetime | None = None,
                 reading: dict | None = None) -> tuple[dt.datetime, dt.datetime, str]:
    """(week_start, resets_at, basis) of the weekly cycle `now` is in.

    basis "account": the newest account reading's resets_at is still ahead; "inferred": the latest
    known resets_at, rolled forward in 7-day steps; else week_bounds_fn's [hub].week_reset /
    ISO week ("configured")."""
    now = _now(now)
    if reading is None:
        reading = _account_reading(conn, account)
    resets = parse(reading["resets_at"]) if reading else None
    if resets is not None and resets > now:
        return resets - dt.timedelta(days=7), resets, "account"
    anchor = latest_known_reset(conn, account) or resets
    if anchor is not None:
        while anchor <= now:
            anchor += dt.timedelta(days=7)
        while anchor - dt.timedelta(days=7) > now:
            anchor -= dt.timedelta(days=7)
        return anchor - dt.timedelta(days=7), anchor, "inferred"
    start, end = week_bounds_fn(conn, cfg, account)(now.astimezone(cfg.tz).date())
    while end <= now:
        start, end = end, end + dt.timedelta(days=7)
    return start, end, "configured"


def age_label(minutes: float | None) -> str:
    """13 -> "13 min ago", 150 -> "2.5 h ago", 4000 -> "2.8 d ago"."""
    if minutes is None:
        return "?"
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{minutes:.0f} min ago"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} h ago"
    return f"{minutes / 1440:.1f} d ago"


def snapshot(conn, cfg, account: str = "default", *, now: dt.datetime | None = None) -> dict:
    """One consistent set of "right now" numbers for status/report/statusline/MCP.

    account_pct     newest account % (account window or poll, whichever is newer) of the current week;
                    None if the newest reading belongs to an earlier week (then last_known_pct is set)
    account_pct_ts / account_pct_age_minutes / account_pct_age   when that reading was taken
    local_usd       live sum of usage_daily since the week start's local date (same rule as the poller)
    by_device       the same sum per device; sum(by_device.values()) == local_usd exactly
    local_pct       100 * local_usd / limit_usd
    other_pct_raw   account_pct - local_pct (can dip below 0 from rounding or logs arriving late)
    other_pct       max(0, other_pct_raw), for display; other_usd is other_pct of the limit
    """
    now = _now(now)
    reading = _account_reading(conn, account)
    start, resets, basis = current_week(conn, cfg, account, now=now, reading=reading)
    start_date = start.astimezone(cfg.tz).date().isoformat()
    by_device = {k: round(v, 2) for k, v in sorted(db.usage_by_device_since(conn, start_date).items()) if v}
    local = round(sum(by_device.values()), 2)
    limit, source = limit_info(conn, cfg)
    local_pct = round(100 * local / limit, 1) if limit else 0.0
    pct = pct_ts = age = last_known = None
    if reading:
        r_resets = parse(reading["resets_at"])
        in_week = (same_reset(reading["resets_at"], _iso(resets)) if r_resets
                   else parse(reading["ts"]) >= start)
        age = round(max(0.0, (now - parse(reading["ts"])).total_seconds() / 60), 1)
        pct_ts = reading["ts"]
        if in_week:
            pct = float(reading["used_pct"])
        else:
            last_known = float(reading["used_pct"])
    other_raw = None if pct is None else round(pct - local_pct, 1)
    other = None if other_raw is None else max(0.0, other_raw)
    return {"account": account, "now": _iso(now), "week_start": _iso(start), "resets_at": _iso(resets),
            "week_basis": basis, "start_date": start_date,
            "account_pct": pct, "account_pct_ts": pct_ts, "account_pct_age_minutes": age,
            "account_pct_age": age_label(age) if pct_ts else None,
            "account_pct_source": reading["source"] if reading else None, "last_known_pct": last_known,
            "local_usd": local, "local_pct": local_pct, "by_device": by_device,
            "limit_usd": limit, "limit_source": source,
            "other_pct": other, "other_pct_raw": other_raw,
            "other_usd": None if other is None else round(other / 100 * limit, 2),
            "remaining_pct": None if pct is None else round(max(0.0, 100 - pct), 1)}


def device_rows(conn, cfg, latest: dict | None, now: dt.datetime, snap: dict | None = None) -> list[dict]:
    """Every known device with its $ this week. week_usd comes from the snapshot (live usage_daily),
    so the rows add up to snapshot()["local_usd"]."""
    if snap is None:
        snap = snapshot(conn, cfg, (latest or {}).get("account") or "default", now=now)
    week_usd: dict[str, float] = dict(snap["by_device"])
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
    """Everything a dashboard or script needs about right now, as plain JSON-able data.

    "snapshot" holds the consistent current numbers (see snapshot()); "latest" is the raw newest
    poll_runs row, kept for its ts/errors (its stored local/other figures can lag the snapshot)."""
    now = _now(now)
    latest = db.latest_poll_run(conn, account)
    snap = snapshot(conn, cfg, account, now=now)
    fc = forecast(conn, cfg, account, now=now)
    return {
        "account": account, "now": _iso(now), "latest": latest, "snapshot": snap,
        "limit_usd": snap["limit_usd"], "limit_source": snap["limit_source"],
        "forecast": fc,
        "calibration": calibrate(conn, cfg, account, now=now, store=False),
        "windows": latest_windows(conn, account),
        "devices": device_rows(conn, cfg, latest, now, snap),
        "anomalies": [{"kind": a["kind"], "ts": a["ts"], "message": a["message"]}
                      for a in detect_anomalies(conn, cfg, account, now=now)],
        "alerts": [{"ts": a["ts"], "message": a["message"]} for a in recent_alerts(conn, account, 20)],
        "headroom": headroom(conn, cfg, now=now, _forecasts={account: fc}),
    }


# ---------- headroom ----------

HEADROOM_FULL_PCT = 95.0     # `usage-poller headroom` exits non-zero when every account is at least this full


def _account_now(conn, account: str) -> dict | None:
    """Latest known weekly window of an account: {used_pct, resets_at, ts} from account_windows or poll_runs."""
    return _account_reading(conn, account)


def headroom(conn, cfg, *, now: dt.datetime | None = None, _forecasts: dict | None = None) -> list[dict]:
    """Every configured account's capacity, most headroom first (unknown accounts last).
    A window whose resets_at has passed counts as reset: used_pct 0, next resets_at a week on."""
    now = _now(now)
    out = []
    for acc in cfg.accounts:
        cur = _account_now(conn, acc.id)
        row = {"account": acc.id, "used_pct": None, "resets_at": None, "hours_to_100": None,
               "projected_pct_at_reset": None}
        if cur:
            resets = parse(cur["resets_at"])
            if resets and resets <= now:
                while resets <= now:
                    resets += dt.timedelta(days=7)
                row.update(used_pct=0.0, resets_at=_iso(resets))
            else:
                fc = (_forecasts or {}).get(acc.id)
                if fc is None:
                    fc = forecast(conn, cfg, acc.id, now=now)
                same = fc and fc.get("as_of") and parse(fc["as_of"]) >= parse(cur["ts"]) - dt.timedelta(minutes=1)
                row.update(used_pct=float(cur["used_pct"]), resets_at=cur["resets_at"],
                           hours_to_100=fc.get("hours_to_100") if same else None,
                           projected_pct_at_reset=fc.get("projected_pct_at_reset") if same else None)
        out.append(row)
    big = float("inf")
    out.sort(key=lambda r: (r["used_pct"] is None, r["used_pct"] if r["used_pct"] is not None else big,
                            r["projected_pct_at_reset"] if r["projected_pct_at_reset"] is not None else big))
    return out


# ---------- weeks ----------

ISO_WEEKDAYS = {d: i for i, d in enumerate(["mon", "tue", "wed", "thu", "fri", "sat", "sun"])}


def parse_week_reset(spec: str) -> tuple[int, dt.time]:
    """"thu 00:30" -> (3, 00:30). Weekday names may be longer ("thursday")."""
    day, _, hm = str(spec).strip().lower().partition(" ")
    if day[:3] not in ISO_WEEKDAYS:
        raise ValueError(f"[hub] week_reset must look like 'thu 00:30', got {spec!r}")
    return ISO_WEEKDAYS[day[:3]], dt.time.fromisoformat((hm.strip() or "00:00").zfill(5))


def latest_known_reset(conn, account: str = "default") -> dt.datetime | None:
    vals = [r[0] for r in conn.execute(
        "SELECT max(resets_at) FROM poll_runs WHERE account=? AND resets_at IS NOT NULL", (account,))]
    vals += [r[0] for r in conn.execute(
        "SELECT max(resets_at) FROM account_windows WHERE account=? AND window='week' AND resets_at IS NOT NULL",
        (account,))]
    ts = [parse(v) for v in vals if v]
    return max(ts) if ts else None


def week_bounds_fn(conn, cfg, account: str = "default"):
    """A function local date -> (week_start, resets_at) as aware datetimes. A week holds the local
    dates from week_start's date up to (not including) resets_at's date, like the poller's sums.

    Boundaries come from the latest known resets_at, stepping 7 days; else [hub].week_reset
    ("thu 00:30", local time); else ISO weeks (Monday 00:00 local)."""
    tz = cfg.tz
    anchor = latest_known_reset(conn, account)
    if anchor is not None:
        anchor_date = anchor.astimezone(tz).date()

        def bounds(d: dt.date):
            k = (d - anchor_date).days // 7 + 1
            end = anchor + dt.timedelta(days=7 * k)
            return end - dt.timedelta(days=7), end
        return bounds
    spec = ((getattr(cfg, "raw", None) or {}).get("hub") or {}).get("week_reset")
    wday, at = parse_week_reset(spec) if spec else (0, dt.time(0, 0))

    def bounds(d: dt.date):
        start = d - dt.timedelta(days=(d.weekday() - wday) % 7)
        s = dt.datetime.combine(start, at, tz)
        e = dt.datetime.combine(start + dt.timedelta(days=7), at, tz)
        return s, e
    return bounds


def weeks(conn, cfg, account: str = "default", limit: int = 12) -> list[dict]:
    """One summary per weekly cycle, newest first.

    Weeks with polls are split on resets_at changes. Past weeks that only have usage_daily rows
    (before polling started, or filled in by `backfill`) are added as "local only": final/peak
    account % and other_pct None, local_usd from usage_daily, polls 0."""
    groups = _week_groups(_pct_runs(conn, account))
    out = []
    covered: list[tuple[dt.date, dt.date]] = []
    for g in groups:
        last = g[-1]
        end = parse(last["resets_at"])
        start = parse(last["week_start"]) if last["week_start"] else end - dt.timedelta(days=7)
        covered.append((start.astimezone(cfg.tz).date(), end.astimezone(cfg.tz).date()))
        out.append({"week_start": last["week_start"], "resets_at": last["resets_at"],
                    "final_account_pct": last["account_pct"], "peak_account_pct": max(r["account_pct"] for r in g),
                    "local_usd": last["local_usd"], "local_pct": last["local_pct"],
                    "other_pct": None if last["other_pct"] is None else max(0.0, last["other_pct"]),
                    "other_pct_raw": last["other_pct"],
                    "by_device": last["by_device"], "polls": len(g), "local_only": False})
    bounds = week_bounds_fn(conn, cfg, account)
    limit_usd, _ = limit_info(conn, cfg)
    local: dict[str, dict] = {}
    for date_s, dev, cost in db.usage_by_date_device(conn):
        d = dt.date.fromisoformat(date_s)
        if any(a <= d < b for a, b in covered):
            continue
        s, e = bounds(d)
        w = local.setdefault(_iso(e), {"week_start": _iso(s), "resets_at": _iso(e), "by_device": {}})
        w["by_device"][dev] = w["by_device"].get(dev, 0.0) + cost
    for w in local.values():
        usd = round(sum(w["by_device"].values()), 2)
        out.append({"week_start": w["week_start"], "resets_at": w["resets_at"], "final_account_pct": None,
                    "peak_account_pct": None, "local_usd": usd, "local_pct": round(100 * usd / limit_usd, 1),
                    "other_pct": None, "other_pct_raw": None,
                    "by_device": {k: round(v, 2) for k, v in sorted(w["by_device"].items())},
                    "polls": 0, "local_only": True})
    out.sort(key=lambda w: parse(w["resets_at"]), reverse=True)
    return out[:limit] if limit else out


def _fmt(ts: str | None, cfg) -> str:
    t = parse(ts)
    return t.astimezone(cfg.tz).strftime("%a %d %b %H:%M") if t else "?"


def report_text(conn, cfg, account: str = "default", *, now: dt.datetime | None = None) -> str:
    """Human-readable summary for `usage-poller report`. Every number comes from one snapshot, so
    the device lines add up to "Known devices" and "Other" = account % - known %."""
    now = _now(now)
    st = status(conn, cfg, account, now=now)
    r, s = st["latest"], st["snapshot"]
    if not r and s["account_pct_ts"] is None and not s["local_usd"]:
        return "No polls yet. Run: usage-poller poll"
    L = [f"[{account}] as of {_fmt(s['now'], cfg)}, resets {_fmt(s['resets_at'], cfg)}"]
    if s["account_pct"] is not None:
        acc = f"{s['account_pct']:.0f}% as of {s['account_pct_age']}"
    elif s["last_known_pct"] is not None:
        acc = f"? (last known {s['last_known_pct']:.0f}% at {_fmt(s['account_pct_ts'], cfg)}, before the reset)"
    else:
        acc = "?"
    L.append(f"  Account (all devices + web): {acc}")
    L.append(f"  Known devices:               {s['local_pct']:.1f}%  (${s['local_usd']:,.2f} of ${s['limit_usd']:,.0f})")
    for d in sorted(st["devices"], key=lambda d: -d["week_usd"]):
        if d["week_usd"]:
            L.append(f"    {d['name']:<26} ${d['week_usd']:,.2f}" + ("  (stale)" if d["stale"] else ""))
    if s["other_pct"] is not None:
        line = f"  Other devices + web:         {s['other_pct']:.1f}%  (~${s['other_usd']:,.0f})"
        if s["other_pct_raw"] < 0:
            line += f"  [raw {s['other_pct_raw']:+.1f}%: rounding or logs not in yet]"
        L.append(line)
    fc = st["forecast"]
    if fc:
        basis = {"window": f"last {fc['basis_hours']:.1f} h", "week_average": "week average"}.get(
            fc["method"], f"last {fc['basis_hours']:.1f} h blended with week average")
        if fc["hits_100_at"]:
            line = f"at this pace you'll hit 100% {_fmt(fc['hits_100_at'], cfg)}"
        else:
            line = f"projected {fc['projected_pct_at_reset']:.0f}% at reset"
        rng = ""
        if fc.get("resets_at") and fc.get("projected_low") is not None:
            rng = f"; range {fc['projected_low']:.0f}-{fc['projected_high']:.0f}% at reset"
        L.append(f"  Forecast: {line} ({fc['pace_pct_per_hour']:.2f} pts/h, {basis}{rng})")
    cal = st["calibration"]
    lim = f"  Limit: ${st['limit_usd']:,.0f} ({st['limit_source']})"
    if cal:
        lim += (f"; estimate from {cal['n']} stretches ~${cal['estimate_usd']:,.0f} "
                f"(median ${cal['median_usd']:,.0f}, {cal['confidence']} confidence)")
        if cal.get("flags"):
            lim += " [" + ", ".join(cal["flags"]) + "]"
    L.append(lim)
    # last 24 h, inside the same week
    if r and r["account_pct"] is not None:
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
    if r and r["errors"]:
        L.append("  Warnings: " + "; ".join(r["errors"]))
    return "\n".join(L)
