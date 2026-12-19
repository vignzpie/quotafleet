"""Notifiers and the sent-alerts log.

Targets (cfg.alerts.notify):
  stdout              print "ALERT: <text>"
  macos               Notification Center via osascript (text passed as argv, never interpolated)
  ntfy:<topic>        POST to https://ntfy.sh/<topic>
  ntfy:<https url>    POST to a self-hosted ntfy topic URL
  webhook:<url>       POST JSON {"text", "content", "account", "pct"} (Slack uses "text", Discord "content")

A failing notifier never raises: it returns a warning string (also printed to stderr).
"""
from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import urllib.parse
import urllib.request

TIMEOUT = 10
TITLE = "Claude usage"

# AppleScript that reads its text from argv, so nothing the message contains is ever parsed as code.
_OSASCRIPT = ("on run argv\n"
              "  display notification (item 1 of argv) with title (item 2 of argv)\n"
              "end run")


def _post(url: str, body: bytes, headers: dict[str, str]) -> None:
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"refusing non-http(s) url {url!r}")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"User-Agent": "usage-poller", **headers})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        resp.read()


def notify_stdout(text: str, **_) -> None:
    print(f"ALERT: {text}", flush=True)


def notify_macos(text: str, **_) -> None:
    subprocess.run(["osascript", "-e", _OSASCRIPT, text, TITLE],
                   check=True, capture_output=True, timeout=TIMEOUT)


def ntfy_url(target: str) -> str:
    if target.startswith(("http://", "https://")):
        return target
    if not target:
        raise ValueError("ntfy target needs a topic")
    return "https://ntfy.sh/" + urllib.parse.quote(target, safe="")


def notify_ntfy(text: str, target: str = "", pct: float | None = None, **_) -> None:
    headers = {"Title": TITLE, "Content-Type": "text/plain; charset=utf-8"}
    if pct is not None and pct >= 90:
        headers["Priority"] = "high"
    _post(ntfy_url(target), text.encode("utf-8"), headers)


def notify_webhook(text: str, target: str = "", account: str = "default", pct: float | None = None, **_) -> None:
    body = json.dumps({"text": text, "content": text, "account": account, "pct": pct}).encode("utf-8")
    _post(target, body, {"Content-Type": "application/json"})


def send(targets: list[str], text: str, account: str = "default", pct: float | None = None) -> list[str]:
    """Send one message to every target. Returns warnings for the ones that failed."""
    warns = []
    for t in targets or []:
        kind, _, arg = t.partition(":")
        try:
            if kind == "stdout":
                notify_stdout(text)
            elif kind == "macos":
                notify_macos(text)
            elif kind == "ntfy":
                notify_ntfy(text, target=arg, pct=pct)
            elif kind == "webhook":
                notify_webhook(text, target=arg, account=account, pct=pct)
            else:
                raise ValueError("unknown notifier")
        except Exception as e:  # never let a notifier crash a poll
            w = f"notify {kind}: {type(e).__name__}: {e}"
            print(f"warning: {w}", file=sys.stderr)
            warns.append(w)
    return warns


# ---------- sent-alerts log (table `alerts`, see db.py) ----------

def already_sent(conn, account: str, key: str) -> bool:
    return conn.execute("SELECT 1 FROM alerts WHERE account=? AND key=?", (account, key)).fetchone() is not None


def record(conn, account: str, kind: str, key: str, message: str, ts: str | None = None) -> bool:
    """Log an alert; False if that key was already logged for this account."""
    ts = ts or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute("INSERT OR IGNORE INTO alerts (ts, account, kind, key, message) VALUES (?,?,?,?,?)",
                       (ts, account, kind, key, message))
    conn.commit()
    return cur.rowcount == 1


def recent(conn, account: str = "default", limit: int = 20) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT ts, kind, message FROM alerts WHERE account=? ORDER BY ts DESC, id DESC LIMIT ?", (account, limit))]
