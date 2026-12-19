"""Command line. `python -m usage_poller <command>` or `usage-poller <command>`."""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import closing

from . import __version__, analytics, config, db, poller


def _cfg(a):
    return config.load(a.config)


def _db(cfg):
    """Connection that `with` closes (sqlite3's own context manager only commits)."""
    return closing(db.connect(cfg.db))


def cmd_poll(a):
    cfg = _cfg(a)
    with _db(cfg) as conn:
        runs = poller.poll(cfg, conn, collect=not a.no_collect)
        analytics.check_alerts(conn, cfg, runs)   # notifiers (incl. "stdout") print/send the messages
    if a.json:
        print(json.dumps([r.to_dict() for r in runs], indent=1))
    else:
        for r in runs:
            acc = "?" if r.account_pct is None else f"{r.account_pct:.0f}%"
            oth = "?" if r.other_pct is None else f"{r.other_pct:.1f}%"
            print(f"[{r.account}] account {acc} | local {r.local_pct:.1f}% (${r.local_usd:,.2f}) | other {oth}"
                  + (f" | warnings: {'; '.join(r.errors)}" if r.errors else ""))
    return 0


def cmd_status(a):
    cfg = _cfg(a)
    with _db(cfg) as conn:
        out = {acc.id: analytics.status(conn, cfg, acc.id) for acc in cfg.accounts}
    print(json.dumps(out, indent=1, default=str))
    return 0


def cmd_report(a):
    cfg = _cfg(a)
    with _db(cfg) as conn:
        for acc in cfg.accounts:
            print(analytics.report_text(conn, cfg, acc.id))
    return 0


def cmd_calibrate(a):
    cfg = _cfg(a)
    with _db(cfg) as conn:
        print(json.dumps({acc.id: analytics.calibrate(conn, cfg, acc.id) for acc in cfg.accounts}, indent=1))
    return 0


def cmd_import_legacy(a):
    from . import legacy
    cfg = _cfg(a)
    with _db(cfg) as conn:
        print(json.dumps(legacy.import_jsonl(conn, a.path, cfg=cfg), indent=1))
    return 0


def cmd_devices(a):
    cfg = _cfg(a)
    with _db(cfg) as conn:
        devs = db.devices(conn)
    for d in devs:
        print(f"{d['id']:<12} {d['name']:<20} {d['kind']:<10} last seen {d['last_seen'] or 'never'}")
    return 0


def cmd_backfill(a):
    cfg = _cfg(a)
    with _db(cfg) as conn:
        try:
            r = poller.backfill(cfg, conn, days=a.days, device_ids=a.device or None)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
    print(json.dumps(r, indent=1))
    return 0


def cmd_headroom(a):
    cfg = _cfg(a)
    with _db(cfg) as conn:
        rows = analytics.headroom(conn, cfg)
    known = [r for r in rows if r["used_pct"] is not None]
    full = bool(known) and all(r["used_pct"] >= analytics.HEADROOM_FULL_PCT for r in known)
    if a.json:
        print(json.dumps(rows, indent=1))
    elif not known:
        print("no account usage known yet; run: usage-poller poll")
    else:
        b = known[0]
        extra = [f"resets {analytics._fmt(b['resets_at'], cfg)}" if b["resets_at"] else None,
                 None if b["projected_pct_at_reset"] is None else f"projected {b['projected_pct_at_reset']:.0f}% at reset",
                 None if b["hours_to_100"] is None else f"100% in {b['hours_to_100']:.1f} h"]
        print(f"{b['account']}\t{b['used_pct']:.0f}% used" + "".join(f", {x}" for x in extra if x))
    return 1 if full else 0


def cmd_serve(a):
    from . import server
    cfg = _cfg(a)
    host, _, port = (a.listen or cfg.listen).rpartition(":")
    server.serve(cfg, host or "127.0.0.1", int(port))
    return 0


def cmd_push(a):
    from . import agent
    r = agent.push(_cfg(a))
    print(json.dumps(r, indent=1))
    return 0 if r.get("ok") else 1


def cmd_install(a):
    from . import service
    print(service.install(_cfg(a), a.what, a.interval, dry_run=a.dry_run))
    return 0


def cmd_uninstall(a):
    from . import service
    print(service.uninstall(_cfg(a), a.what, dry_run=a.dry_run))
    return 0


def cmd_init(a):
    from . import setup
    return setup.init(a.path, yes=a.yes, force=a.force, hub=a.hub, agent_url=a.agent)


def cmd_statusline(a):
    from . import statusline
    return statusline.run(a.config)


def cmd_export(a):
    from . import export
    cfg = _cfg(a)
    try:
        with _db(cfg) as conn:
            text = export.export(conn, cfg, what=a.what, fmt=a.format, since=a.since, account=a.account)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    export.write(text, a.out)
    return 0


def version_text() -> str:
    import platform
    import sqlite3
    return (f"usage-poller {__version__} (Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}, "
            f"{platform.system() or sys.platform})")


def cmd_mcp(a):
    from . import mcp
    return mcp.serve(a.config)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="usage-poller", description="Track Claude subscription usage across devices.")
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("--version", action="version", version=version_text())
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("poll", help="fetch account %%, collect devices, store one snapshot")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-collect", action="store_true", help="only fetch the account %%")
    s.set_defaults(fn=cmd_poll)
    s = sub.add_parser("status", help="current numbers as JSON")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("report", help="human-readable summary, forecast and limit estimate")
    s.set_defaults(fn=cmd_report)
    s = sub.add_parser("calibrate", help="estimate your weekly $ limit from history")
    s.set_defaults(fn=cmd_calibrate)
    s = sub.add_parser("import-legacy", help="import v0.1 data/snapshots.jsonl")
    s.add_argument("path")
    s.set_defaults(fn=cmd_import_legacy)
    s = sub.add_parser("backfill", help="collect past days of usage for hub-collected devices")
    s.add_argument("--days", type=int, default=poller.BACKFILL_DAYS, help="how far back (default %(default)s)")
    s.add_argument("--device", action="append", metavar="ID", help="only this device (repeatable)")
    s.set_defaults(fn=cmd_backfill)
    s = sub.add_parser("headroom", help="print the account with the most capacity left "
                                        f"(exit 1 if all are >= {analytics.HEADROOM_FULL_PCT:g}%%)")
    s.add_argument("--json", action="store_true", help="every account, most headroom first")
    s.set_defaults(fn=cmd_headroom)
    s = sub.add_parser("devices", help="list known devices")
    s.set_defaults(fn=cmd_devices)
    s = sub.add_parser("serve", help="run the dashboard + API (+ ingest if a token is set)")
    s.add_argument("--listen", help="host:port (default from config)")
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("push", help="agent mode: collect this device and push to the hub")
    s.set_defaults(fn=cmd_push)
    s = sub.add_parser("install", help="install a background job")
    s.add_argument("what", choices=["poll", "serve", "push"])
    s.add_argument("--interval", type=int, default=300)
    s.add_argument("--dry-run", action="store_true", help="print the files and commands, change nothing")
    s.set_defaults(fn=cmd_install)
    s = sub.add_parser("uninstall", help="remove a background job")
    s.add_argument("what", choices=["poll", "serve", "push"])
    s.add_argument("--dry-run", action="store_true", help="print the commands, change nothing")
    s.set_defaults(fn=cmd_uninstall)
    s = sub.add_parser("init", help="write a starter config for this machine")
    s.add_argument("--path", help="where to write (default ~/.config/usage-poller/config.toml)")
    s.add_argument("--yes", "-y", action="store_true", help="accept detected defaults, ask nothing")
    s.add_argument("--force", action="store_true", help="overwrite an existing file")
    s.add_argument("--hub", action="store_true", help="this machine is the hub: generate an ingest token")
    s.add_argument("--agent", metavar="HUB_URL", help="this machine pushes to the hub at HUB_URL")
    s.set_defaults(fn=cmd_init)
    s = sub.add_parser("statusline", help="Claude Code status line: record rate_limits from stdin, print one line")
    s.set_defaults(fn=cmd_statusline)
    s = sub.add_parser("export", help="write daily usage, polls, weeks or account windows as CSV/JSON")
    s.add_argument("--what", choices=["daily", "runs", "weeks", "account"],
                   help="which table (default daily; not used with --format artifact)")
    s.add_argument("--format", choices=["csv", "json", "jsonl", "artifact"], default="csv",
                   help="artifact: {rows, meta} with the latest poll per day, for dashboards (default %(default)s)")
    s.add_argument("--since", metavar="DATE", help="YYYY-MM-DD or e.g. 30d")
    s.add_argument("--account", metavar="ID", help="only this account (artifact: default the first)")
    s.add_argument("--out", "-o", metavar="FILE", help="write here instead of stdout")
    s.set_defaults(fn=cmd_export)
    s = sub.add_parser("mcp", help="read-only MCP server over stdio (for `claude mcp add`)")
    s.set_defaults(fn=cmd_mcp)
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except FileNotFoundError as e:
        print(e, file=sys.stderr)
        return 2
