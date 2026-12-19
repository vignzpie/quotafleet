#!/usr/bin/env python3
"""usage-poller: how much of your Claude weekly limit did your *other* devices use?

Each run:
  1. reads the account-wide weekly % from `hermes usage --json` (the same numbers /usage shows),
  2. adds up what this setup used locally since the week started:
       - Claude Code on every device in config.json, via ccusage (Pi logs pulled with rsync first),
       - Hermes on this Mac, from every profile's state.db (opened read-only),
  3. appends one line to data/snapshots.jsonl:
       other devices + web = account % - local $ / limit $.

Commands:
  poll.py            take one snapshot (what launchd runs every 5 minutes)
  poll.py report     latest numbers, today's change and a limit estimate
  poll.py export     write data/account.json for the dashboard (latest reading per day)
"""
import datetime as dt
import fcntl
import glob
import json
import os
import sqlite3
import subprocess
import sys
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
SNAPS = os.path.join(DATA, "snapshots.jsonl")
CCUSAGE = os.path.join(HERE, "node_modules", ".bin", "ccusage")
CFG = json.load(open(os.path.join(HERE, "config.json")))
TZ = ZoneInfo(CFG.get("timezone", "UTC"))
LIMIT = float(CFG["limit_usd"])
x = os.path.expanduser


def run(cmd, env=None, timeout=120):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, **(env or {})})
    if p.returncode != 0:
        raise RuntimeError(f"{os.path.basename(cmd[0])} exited {p.returncode}: {p.stderr.strip()[-300:]}")
    return p.stdout


def account():
    """Account-wide limits from Anthropic, through Hermes's OAuth token handling."""
    d = json.loads(run([x(CFG["hermes_bin"]), "usage", "--json"], timeout=60))
    if d.get("unavailable_reason"):
        raise RuntimeError(d["unavailable_reason"])
    w = {w["label"]: w for w in d.get("windows", [])}
    week = w.get("Current week")
    if not week:
        raise RuntimeError(f"no 'Current week' window in hermes usage output: {list(w)}")
    surf = next((s.split(":", 1)[1].strip() for s in d.get("details", []) if s.startswith("This week by surface")), None)
    return {
        "account_pct": week["used_percent"],
        "resets_at": week["resets_at"],
        "fable_pct": (w.get("Fable week") or {}).get("used_percent"),
        "surfaces": surf,
    }


def sync(dev):
    s = dev.get("sync")
    if not s:
        return None
    dest = os.path.join(x(dev["claude_dir"]), "projects") + "/"
    os.makedirs(dest, exist_ok=True)
    ssh = f"ssh -i {x(s['key'])} -o BatchMode=yes -o ConnectTimeout=8"
    try:
        run(["rsync", "-a", "--prune-empty-dirs", "--include=*/", "--include=*.jsonl", "--exclude=*",
             "-e", ssh, f"{s['host']}:{s['remote_dir']}", dest], timeout=120)
        return True
    except Exception as e:  # offline device: fall back to the logs already copied
        return f"sync failed, using last copy: {e}"


def claude_code(dev, since_local_date):
    """Claude Code cost for one device since a local date, via ccusage."""
    out = run([CCUSAGE, "claude", "daily", "--json", "--offline", "--timezone", str(TZ),
               "--since", since_local_date.strftime("%Y%m%d")],
              env={"CLAUDE_CONFIG_DIR": x(dev["claude_dir"])})
    rows = json.loads(out).get("daily", []) if out.strip() else []
    return round(sum(r.get("totalCost", 0) for r in rows), 2)


def hermes(since_ts):
    """Hermes estimated cost per profile for sessions started since the reset."""
    home = x(CFG["hermes_home"])
    dbs = {"default": f"{home}/state.db"}
    for p in sorted(glob.glob(f"{home}/profiles/*/state.db")):
        dbs[p.split("/")[-2]] = p
    out = {}
    for name, path in dbs.items():
        if not os.path.exists(path):
            continue
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            (c,) = con.execute("SELECT coalesce(sum(estimated_cost_usd),0) FROM sessions WHERE started_at >= ?",
                               (since_ts,)).fetchone()
        finally:
            con.close()
        out[name] = round(c, 2)
    return out


def poll():
    os.makedirs(DATA, exist_ok=True)
    lock = open(os.path.join(DATA, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another poll is running; skipping")
        return
    now = dt.datetime.now(dt.timezone.utc)
    snap = {"ts": now.isoformat(timespec="seconds"), "errors": []}
    try:
        snap.update(account())
    except Exception as e:
        snap["errors"].append(f"account: {e}")
    # Week window: the reset Anthropic reports, minus 7 days. Without it, skip the local side.
    if "resets_at" in snap:
        reset = dt.datetime.fromisoformat(snap["resets_at"])
        start = reset - dt.timedelta(days=7)
        snap["week_start"] = start.isoformat()
        local = {}
        for dev in CFG["devices"]:
            r = sync(dev)
            if isinstance(r, str):
                snap["errors"].append(f"{dev['name']}: {r}")
            try:
                # ccusage groups by local date; the week starts mid-date-boundary (00:30 local here),
                # so usage in that first half hour may land in the previous week. Small on purpose.
                local[f"{dev['name']}_claude_code"] = claude_code(dev, start.astimezone(TZ).date())
            except Exception as e:
                snap["errors"].append(f"{dev['name']} ccusage: {e}")
        try:
            for prof, c in hermes(start.timestamp()).items():
                local[f"hermes_{prof}"] = c
        except Exception as e:
            snap["errors"].append(f"hermes db: {e}")
        snap["local"] = local
        snap["local_usd"] = round(sum(local.values()), 2)
        snap["limit_usd"] = LIMIT
        snap["local_pct"] = round(100 * snap["local_usd"] / LIMIT, 1)
        if "account_pct" in snap:
            snap["other_pct"] = round(snap["account_pct"] - snap["local_pct"], 1)
            snap["other_usd"] = round(snap["other_pct"] / 100 * LIMIT, 2)
    with open(SNAPS, "a") as f:
        f.write(json.dumps(snap) + "\n")
    print(json.dumps(snap, indent=1))


def load():
    if not os.path.exists(SNAPS):
        return []
    return [json.loads(l) for l in open(SNAPS) if l.strip()]


def good(rows):
    return [r for r in rows if "account_pct" in r and "local_usd" in r]


def report():
    rows = good(load())
    if not rows:
        print("No complete snapshots yet. Run: poll.py")
        return
    r = rows[-1]
    t = dt.datetime.fromisoformat(r["ts"]).astimezone(TZ)
    print(f"As of {t:%a %d %b %H:%M} (limit assumed ${LIMIT:,.0f}, resets {dt.datetime.fromisoformat(r['resets_at']).astimezone(TZ):%a %d %b %H:%M})")
    print(f"  Account (all devices + web): {r['account_pct']:.0f}%")
    print(f"  This setup:                  {r['local_pct']:.1f}%  (${r['local_usd']:,.2f})")
    for k, v in r["local"].items():
        if v:
            print(f"    {k:<26} ${v:,.2f}")
    print(f"  Other devices + web:         {r['other_pct']:.1f}%  (~${r['other_usd']:,.0f})")
    if r.get("errors"):
        print("  Warnings:", "; ".join(r["errors"]))
    # Change over the last 24 hours, inside the same week.
    day_ago = dt.datetime.fromisoformat(r["ts"]) - dt.timedelta(hours=24)
    same = [s for s in rows if s["resets_at"] == r["resets_at"] and dt.datetime.fromisoformat(s["ts"]) >= day_ago]
    if len(same) > 1:
        a = same[0]
        print(f"  Last {(dt.datetime.fromisoformat(r['ts']) - dt.datetime.fromisoformat(a['ts'])).total_seconds()/3600:.1f}h: "
              f"account +{r['account_pct']-a['account_pct']:.0f} pts, this setup +${r['local_usd']-a['local_usd']:,.2f}, "
              f"other devices +{r['other_pct']-a['other_pct']:.1f} pts")
    calibrate(rows)


def calibrate(rows):
    """Each stretch where the account % rose by >= 3 points gives local$ / points.
    If other devices were busy too, that ratio comes out too low, so the higher values
    are closer to the real limit. Shown as a hint, never applied automatically."""
    est = []
    for a, b in zip(rows, rows[1:]):
        if a["resets_at"] != b["resets_at"]:
            continue
        dp, dl = b["account_pct"] - a["account_pct"], b["local_usd"] - a["local_usd"]
        if dp >= 3 and dl > 0:
            est.append(dl / (dp / 100))
    if len(est) >= 3:
        est.sort()
        print(f"  Limit estimate from {len(est)} stretches: up to ~${est[int(len(est)*0.9)]:,.0f} "
              f"(median ${est[len(est)//2]:,.0f}); config uses ${LIMIT:,.0f}")


def export():
    rows = good(load())
    by_day = {}
    for r in rows:
        d = dt.datetime.fromisoformat(r["ts"]).astimezone(TZ).date().isoformat()
        by_day[d] = {"date": d, "at": r["ts"], "account_pct": r["account_pct"], "local_pct": r["local_pct"],
                     "other_pct": r["other_pct"], "local_usd": r["local_usd"], "limit_usd": r["limit_usd"]}
    out = {"rows": [by_day[k] for k in sorted(by_day)],
           "meta": [{"label": "how", "value": "Latest usage-poller snapshot per day: account-wide weekly % from "
                     "`hermes usage --json`, local usage from ccusage (Claude Code on each device) and Hermes "
                     "state.db files."},
                    {"label": "poll.py", "value": open(__file__).read()}]}
    path = os.path.join(DATA, "account.json")
    json.dump(out, open(path, "w"))
    print(f"wrote {path} ({len(out['rows'])} days)")


if __name__ == "__main__":
    {"report": report, "export": export}.get(sys.argv[1] if len(sys.argv) > 1 else "", poll)()
