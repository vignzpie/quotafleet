"""Agent mode: collect this device's usage and push it to the hub's ingest API.

Config (on the pushing device):

    [agent]
    hub_url = "http://hub.local:8787"
    device  = "work-laptop"      # a [[devices]] entry in this file
    days    = 35                 # how far back to re-send (rows are upserted, so overlap is free)
    account = false              # true: also fetch [account] windows here and send them
    # token = "..."              # or [hub].ingest_token, or env USAGE_POLLER_TOKEN

What is sent: the payload from ingest.build_payload -- per-day cost/token rows, plus account
windows when `account = true`. Never log contents, never any credential except the ingest token,
which only goes in the Authorization header.

If the hub can't be reached the payload is spooled to ~/.local/state/usage-poller/spool/ and sent,
oldest first, at the start of the next push.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import ipaddress
import secrets
import ssl
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import __version__, account, ingest, sources

DEFAULT_DAYS = 35
TIMEOUT_S = 20
RETRIES = 2              # extra attempts after the first
BACKOFF_S = 2.0          # 2s, then 4s
SPOOL_MAX_FILES = 200    # each payload covers `days` days, so old spool files are mostly redundant
TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504}

_sleep = time.sleep      # patched in tests


def spool_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "usage-poller", "spool")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib would carry the Authorization header to the new location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Redirects are refused and https certificates/hostnames are always verified (explicit context, so a
# process-wide ssl default can't weaken it). Only http(s) hub URLs are accepted (see check_hub_url).
_opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_hub_url(hub_url: str) -> tuple[str, list[str]]:
    """-> (ingest URL, warnings). Raises ValueError for anything but an http(s) URL with a host."""
    u = urlsplit(str(hub_url).strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("[agent] hub_url must be an http:// or https:// URL, e.g. \"https://hub.local:8787\"")
    if u.username or u.password:
        raise ValueError("[agent] hub_url must not contain credentials; use [agent] token")
    if u.query or u.fragment:
        raise ValueError("[agent] hub_url must not contain a query or fragment")
    warns = []
    if u.scheme == "http" and not is_loopback(u.hostname):
        warns.append("hub_url is plain http: the ingest token crosses the network unencrypted "
                     "(fine on a trusted LAN or a VPN like Tailscale; otherwise use https)")
    return f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}/api/ingest", warns


def _urlopen(req: urllib.request.Request, timeout: float):
    return _opener.open(req, timeout=timeout)


class PushError(Exception):
    def __init__(self, msg: str, transient: bool, status: int | None = None):
        super().__init__(msg)
        self.transient = transient
        self.status = status


def _post(url: str, token: str, body: bytes) -> dict:
    """POST once per attempt, retrying transient failures. Raises PushError."""
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": f"usage-poller/{__version__}",
    })
    last: PushError | None = None
    for attempt in range(RETRIES + 1):
        if attempt:
            _sleep(BACKOFF_S * 2 ** (attempt - 1))
        try:
            with _urlopen(req, TIMEOUT_S) as r:
                raw = r.read()
            try:
                return json.loads(raw) if raw.strip() else {}
            except ValueError:
                return {}
        except urllib.error.HTTPError as e:
            e.close()
            last = PushError(f"hub answered HTTP {e.code}", e.code in TRANSIENT_HTTP, e.code)
            if not last.transient:
                raise last
        except (urllib.error.URLError, OSError) as e:   # refused, DNS, timeout, reset
            reason = getattr(e, "reason", e)
            last = PushError(f"hub unreachable: {reason}", True)
    assert last is not None
    raise last


# ---------- spool ----------

def _spool_files(d: str) -> list[str]:
    if not os.path.isdir(d):
        return []
    return sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(".json"))


def _spool_write(d: str, payload: dict) -> str:
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        os.chmod(d, 0o700)   # payloads are private usage data
    except OSError:
        pass
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = os.path.join(d, f"{stamp}-{secrets.token_hex(4)}.json")
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(payload, f)
    os.replace(tmp, path)
    files = _spool_files(d)
    for old in files[:max(0, len(files) - SPOOL_MAX_FILES)]:
        os.remove(old)
    return path


# ---------- push ----------

def agent_options(cfg) -> dict:
    return dict(cfg.raw.get("agent", {}) or {})


def build(cfg, now: dt.datetime | None = None) -> tuple[dict, list[str]]:
    """Collect this device's sources (and optionally the account) -> (payload, warnings)."""
    opts = agent_options(cfg)
    if not cfg.this_device:
        raise ValueError("agent mode needs [agent] device = \"<id of a [[devices]] entry>\"")
    dev = cfg.device(cfg.this_device)
    days = int(opts.get("days", DEFAULT_DAYS))
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now.astimezone(cfg.tz) - dt.timedelta(days=days)).date().isoformat()
    rows, warns = [], []
    for scfg in dev.sources:
        try:
            r, w = sources.make(dev, scfg, cfg).collect(since)
            rows += r
            warns += w
        except Exception as e:
            warns.append(f"{dev.id}/{scfg.type}: {e}")
    for r in rows:
        r.device = dev.id
    wins = []
    if opts.get("account"):
        for acc in cfg.accounts:
            try:
                wins += account.fetch(acc, cfg)
            except Exception as e:
                warns.append(f"account {acc.id}: {e}")
    meta = {"sources": [s.type for s in dev.sources], "agent": __version__, "days": days}
    return ingest.build_payload(dev.id, dev.name, rows, wins, meta), warns


def push(cfg, payload: dict | None = None) -> dict:
    """Send the spool (oldest first), then this run's payload. Spool it if the hub is unreachable."""
    opts = agent_options(cfg)
    if not cfg.hub_url:
        raise ValueError("agent mode needs [agent] hub_url = \"http://<hub>:8787\"")
    token = opts.get("token") or cfg.ingest_token or os.environ.get("USAGE_POLLER_TOKEN")
    if not token:
        raise ValueError("no ingest token: set [agent] token, [hub] ingest_token or env USAGE_POLLER_TOKEN")
    url, url_warns = check_hub_url(cfg.hub_url)
    warns: list[str] = []
    if payload is None:
        payload, warns = build(cfg)
    warns += url_warns

    d = spool_dir()
    summary = {"device": payload["device"]["id"], "hub": cfg.hub_url,
               "rows": len(payload.get("usage_daily", [])),
               "account_windows": len(payload.get("account_windows", [])),
               "spool_sent": 0, "spool_rejected": 0, "sent": False, "spooled": None,
               "spool_pending": 0, "warnings": warns, "error": None}

    blocked: PushError | None = None
    for path in _spool_files(d):
        try:
            with open(path) as f:
                old = json.load(f)
        except (OSError, ValueError):
            os.replace(path, path + ".rejected")
            summary["spool_rejected"] += 1
            continue
        try:
            _post(url, token, json.dumps(old).encode())
        except PushError as e:
            if e.transient or e.status in (401, 403):
                blocked = e          # hub down or token wrong: keep the spool, try again next time
                break
            os.replace(path, path + ".rejected")   # hub refused this payload itself (e.g. 400)
            summary["spool_rejected"] += 1
            continue
        os.remove(path)
        summary["spool_sent"] += 1

    err = blocked
    if err is None:
        try:
            summary["response"] = _post(url, token, json.dumps(payload).encode())
            summary["sent"] = True
        except PushError as e:
            err = e
    if err is not None:
        summary["error"] = str(err)
        if err.transient or err.status in (401, 403):
            summary["spooled"] = _spool_write(d, payload)
    summary["spool_pending"] = len(_spool_files(d))
    summary["ok"] = summary["sent"]
    return summary
