"""Account-wide limit windows (the numbers /usage shows), for the whole subscription.

Sources:
  hermes   run `hermes usage --json` (Hermes handles the OAuth token and its refresh)
  oauth    read Claude Code's OAuth access token (read-only) and call the usage endpoint directly
  statusline  no network: the latest windows `usage-poller statusline` stored from Claude Code's
              status line JSON (rate_limits); see docs/integrations.md
  none     skip; the dashboard then shows local usage only

oauth options:
  credentials_file  = "~/.claude/.credentials.json"   default on Linux; on macOS the Keychain item
                                                       "Claude Code-credentials" is tried first
  keychain_service  = "Claude Code-credentials"
  min_interval_s    = 120     serve the cached response if it is younger than this
  timeout_s         = 20
  cache_file        = "<db>.account-cache.json"        last good response (never the token)

The token is never refreshed here: refresh tokens rotate, so refreshing would log Claude Code out.
When it has expired, open Claude Code once and it renews it.

statusline options:
  max_age_s         = 1800    newer readings only; older -> error (so a stale % is never recorded as current)
"""
from __future__ import annotations

import datetime as dt
import email.utils
import json
import math
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from . import __version__
from .config import AccountCfg, expand
from .models import AccountWindow
from .sources.base import run

WINDOW_NAMES = {"current week": "week", "fable week": "week_fable", "opus week": "week_opus",
                "sonnet week": "week_sonnet", "current session": "five_hour", "5h": "five_hour"}

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
KEYCHAIN_SERVICE = "Claude Code-credentials"
DEFAULT_CREDENTIALS = "~/.claude/.credentials.json"
DEFAULT_RETRY_AFTER_S = 300
MAX_RETRY_AFTER_S = 24 * 3600
RENEW_HINT = "open Claude Code once (any command) so it renews its login; usage-poller never refreshes tokens itself"


class AuthError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would carry the Authorization header (the OAuth token) to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def _urlopen(req, timeout):
    return _opener.open(req, timeout=timeout)


def _check_url(url: str) -> str:
    """The token only goes to https URLs (plain http only to this machine, for tests/proxies)."""
    from urllib.parse import urlsplit
    u = urlsplit(str(url))
    host = (u.hostname or "").lower()
    if u.scheme == "https" and host:
        return url
    if u.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return url
    raise AuthError("oauth url must be https:// (the OAuth token is sent to it)")


def fetch(acc: AccountCfg, cfg=None) -> list[AccountWindow]:
    if acc.source == "none":
        return []
    if acc.source == "hermes":
        return fetch_hermes(acc)
    if acc.source == "oauth":
        return fetch_oauth(acc, cache_path(acc, cfg))
    if acc.source == "statusline":
        return fetch_statusline(acc, cfg)
    raise ValueError(f"unknown account source {acc.source!r}")


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- hermes

SURFACE_RE = re.compile(r"\s*(.+?)\s+(-?\d+(?:\.\d+)?)\s*%\s*$")
NUM_RE = re.compile(r"-?\d+(?:[.,]\d+)*(?:\.\d+)?")


def _f(s: str) -> float:
    return float(s.replace(",", ""))


def parse_hermes_details(details: list) -> dict:
    """Pick the structured bits out of hermes' free-text detail lines.

    "This week by surface: Claude Code 99%, Chats 1%"  -> {"surfaces": {"Claude Code": 99, "Chats": 1}}
    "Extra usage: off" / "Extra usage: 12.00 / 50.00 USD (24%)" -> {"extra_usage": {"is_enabled", ...}}
    "Usage credits spent: 0.00 USD"                    -> {"credits_spent": 0.0, "credits_currency": "USD"}
    """
    out: dict = {}
    for line in details or []:
        if not isinstance(line, str) or ":" not in line:
            continue
        key, val = (x.strip() for x in line.split(":", 1))
        k = key.lower()
        if k.startswith("this week by surface") or k == "surfaces":
            surf = {}
            for part in val.split(","):
                m = SURFACE_RE.match(part)
                if m:
                    n = float(m.group(2))
                    surf[m.group(1).strip()] = int(n) if n.is_integer() else n
            if surf:
                out["surfaces"] = surf
        elif k.startswith("extra usage"):
            low = val.lower()
            ex: dict = {"is_enabled": not (low.startswith("off") or low.startswith("disabled") or low == "no"),
                        "text": val}
            pct = re.search(r"(-?\d+(?:\.\d+)?)\s*%", val)
            if pct:
                ex["utilization"] = float(pct.group(1))
            nums = [_f(n) for n in NUM_RE.findall(re.sub(r"-?\d+(?:\.\d+)?\s*%", "", val))]
            if len(nums) >= 2:
                ex["used_credits"], ex["monthly_limit"] = nums[0], nums[1]
            elif len(nums) == 1:
                ex["used_credits"] = nums[0]
            cur = re.search(r"\b([A-Z]{3})\b", val)
            if cur:
                ex["currency"] = cur.group(1)
            out["extra_usage"] = ex
        elif k.startswith("usage credits spent") or k.startswith("credits spent"):
            nums = NUM_RE.findall(val)
            if nums:
                out["credits_spent"] = _f(nums[0])
            cur = re.search(r"\b([A-Z]{3})\b", val)
            if cur:
                out["credits_currency"] = cur.group(1)
    return out


def fetch_hermes(acc: AccountCfg) -> list[AccountWindow]:
    d = json.loads(run([expand(acc.options.get("hermes_bin", "~/.local/bin/hermes")), "usage", "--json"],
                       timeout=float(acc.options.get("timeout_s", 60))))
    if d.get("unavailable_reason"):
        raise RuntimeError(d["unavailable_reason"])
    ts = d.get("fetched_at") or _now_iso()
    details = d.get("details", [])
    parsed = parse_hermes_details(details)
    out = []
    for w in d.get("windows", []):
        label = w["label"].strip().lower()
        out.append(AccountWindow(ts=ts, window=WINDOW_NAMES.get(label, label.replace(" ", "_")),
                                 used_pct=float(w["used_percent"]), resets_at=w.get("resets_at"),
                                 account=acc.id, raw={"details": details, "label": w["label"], **parsed}))
    return out


# ---------------------------------------------------------------- oauth

def cache_path(acc: AccountCfg, cfg=None) -> str | None:
    if acc.options.get("cache_file"):
        return expand(acc.options["cache_file"])
    db = getattr(cfg, "db", None)
    if db and db != ":memory:":
        return db + ".account-cache.json"
    return None


def _token_from_json(text: str, where: str) -> tuple[str, float | None]:
    try:
        d = json.loads(text)
    except ValueError:
        raise AuthError(f"Claude Code credentials in {where} are not valid JSON") from None
    o = d.get("claudeAiOauth") if isinstance(d, dict) else None
    if not isinstance(o, dict) or not o.get("accessToken"):
        raise AuthError(f"no claudeAiOauth.accessToken in {where}; sign in to Claude Code first")
    exp = o.get("expiresAt")
    return o["accessToken"], (float(exp) if isinstance(exp, (int, float)) else None)


def read_token(opts: dict) -> tuple[str, float | None]:
    """(access token, expiresAt in ms or None). Read-only; never logs or stores the token."""
    if opts.get("credentials_file"):
        path = expand(opts["credentials_file"])
        try:
            with open(path) as f:
                return _token_from_json(f.read(), path)
        except OSError as e:
            raise AuthError(f"cannot read credentials_file {path}: {e.strerror}") from None
    if sys.platform == "darwin":
        service = opts.get("keychain_service", KEYCHAIN_SERVICE)
        try:
            p = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                               capture_output=True, text=True, timeout=15)
            if p.returncode == 0 and p.stdout.strip():
                return _token_from_json(p.stdout.strip(), f"Keychain item {service!r}")
        except (OSError, subprocess.TimeoutExpired):
            pass
    path = expand(DEFAULT_CREDENTIALS)
    if os.path.exists(path):
        with open(path) as f:
            return _token_from_json(f.read(), path)
    raise AuthError("no Claude Code login found (Keychain item 'Claude Code-credentials' or "
                    f"{DEFAULT_CREDENTIALS}); sign in to Claude Code, or set credentials_file")


def parse_oauth_usage(d: dict, ts: str, account: str = "default", cached: bool = False) -> list[AccountWindow]:
    """seven_day -> week, five_hour -> five_hour, seven_day_<x> -> week_<x>, extra_usage -> extra_usage.
    Unknown buckets that look like {utilization, resets_at} are kept under their own name."""
    out = []
    for key, v in (d or {}).items():
        if not isinstance(v, dict):
            continue
        if key == "extra_usage":
            util = v.get("utilization")
            out.append(AccountWindow(ts=ts, window="extra_usage",
                                     used_pct=float(util) if isinstance(util, (int, float)) else 0.0,
                                     resets_at=v.get("resets_at"), account=account,
                                     raw={"key": key, "cached": cached, **v}))
            continue
        util = v.get("utilization")
        if not isinstance(util, (int, float)) or isinstance(util, bool):
            continue
        if key == "seven_day":
            name = "week"
        elif key.startswith("seven_day_"):
            name = "week_" + key[len("seven_day_"):]
        else:
            name = key
        out.append(AccountWindow(ts=ts, window=name, used_pct=float(util), resets_at=v.get("resets_at"),
                                 account=account, raw={"key": key, "cached": cached}))
    return out


def _load_cache(path: str | None, acc_id: str) -> dict:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            d = json.load(f)
        e = d.get(acc_id) if isinstance(d, dict) else None
        return e if isinstance(e, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(path: str | None, acc_id: str, entry: dict) -> None:
    if not path:
        return
    try:
        with open(path) as f:
            d = json.load(f)
        d = d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        d = {}
    d[acc_id] = entry
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".account-cache.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(d, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _retry_after(value, now: float) -> float:
    """Seconds to wait from a Retry-After header: delta-seconds or an HTTP date. Anything odd
    (garbage, NaN, inf, absurdly long) falls back to the default or is clamped to 24 h."""
    if not isinstance(value, str) or not value.strip():
        return DEFAULT_RETRY_AFTER_S
    value = value.strip()[:100]
    wait: float | None = None
    try:
        wait = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
            if when.tzinfo is None:          # "-0000" / no zone: HTTP dates are GMT
                when = when.replace(tzinfo=dt.timezone.utc)
            wait = when.timestamp() - now
        except (TypeError, ValueError, IndexError, OverflowError):
            return DEFAULT_RETRY_AFTER_S
    if wait is None or not math.isfinite(wait):
        return DEFAULT_RETRY_AFTER_S
    return min(MAX_RETRY_AFTER_S, max(0.0, wait))


def _num(v, default: float = 0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _from_cache(entry: dict, acc: AccountCfg, **extra) -> list[AccountWindow]:
    wins = parse_oauth_usage(entry["data"], entry.get("ts") or _now_iso(), acc.id, cached=True)
    for w in wins:
        w.raw.update(extra)
    return wins


def fetch_oauth(acc: AccountCfg, cache_file: str | None = None, now: float | None = None) -> list[AccountWindow]:
    opts = acc.options
    now = time.time() if now is None else now
    entry = _load_cache(cache_file, acc.id)
    has_data = isinstance(entry.get("data"), dict)
    if has_data and now - _num(entry.get("fetched_at")) < float(opts.get("min_interval_s", 120)):
        return _from_cache(entry, acc)
    backoff = min(_num(entry.get("backoff_until")), now + MAX_RETRY_AFTER_S)
    if backoff > now:
        if has_data:
            return _from_cache(entry, acc, stale=True, backoff_until=backoff)
        raise RuntimeError(f"usage endpoint rate-limited; retrying in {int(backoff - now)}s")

    url = _check_url(opts.get("url", USAGE_URL))
    token, expires_ms = read_token(opts)
    if expires_ms is not None and expires_ms / 1000 <= now:
        raise AuthError(f"Claude Code's OAuth token has expired; {RENEW_HINT}")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": f"usage-poller/{__version__}",
        "Accept": "application/json",
    })
    del token
    try:
        with _urlopen(req, timeout=float(opts.get("timeout_s", 20))) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        e.close()
        if 300 <= e.code < 400:
            raise RuntimeError(f"usage endpoint redirected (HTTP {e.code}); not following it with the token") from None
        if e.code in (401, 403):
            raise AuthError(f"usage endpoint rejected the OAuth token (HTTP {e.code}); {RENEW_HINT}") from None
        if e.code == 429:
            wait = _retry_after(e.headers.get("Retry-After") if e.headers else None, now)
            entry["backoff_until"] = now + wait
            _save_cache(cache_file, acc.id, entry)
            if has_data:
                return _from_cache(entry, acc, stale=True, backoff_until=entry["backoff_until"])
            raise RuntimeError(f"usage endpoint rate-limited (HTTP 429); retrying in {int(wait)}s") from None
        raise RuntimeError(f"usage endpoint returned HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"usage endpoint unreachable: {e.reason}") from None
    except (OSError, ValueError) as e:  # timeouts during read, resets, malformed responses
        raise RuntimeError(f"usage endpoint request failed: {type(e).__name__}") from None
    finally:
        req.headers.pop("Authorization", None)
    try:
        data = json.loads(body)
    except ValueError:
        raise RuntimeError("usage endpoint returned something that is not JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("usage endpoint returned an unexpected shape")
    ts = dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(timespec="seconds")
    _save_cache(cache_file, acc.id, {"fetched_at": now, "ts": ts, "data": data})
    return parse_oauth_usage(data, ts, acc.id)


# ---------------------------------------------------------------- statusline

STATUSLINE_MAX_AGE_S = 1800


def fetch_statusline(acc: AccountCfg, cfg=None, now: float | None = None) -> list[AccountWindow]:
    """Latest stored window of each kind for this account, as captured by `usage-poller statusline`.

    No network. Only readings within max_age_s of now are returned; readings from an older capture
    than the newest one are dropped, so all returned windows come from the same moment-ish."""
    import sqlite3
    path = getattr(cfg, "db", None)
    if not path:
        raise RuntimeError("account source 'statusline' needs the hub database")
    if path != ":memory:" and not os.path.exists(path):
        raise RuntimeError("no statusline data yet: add `usage-poller statusline` as Claude Code's statusLine")
    now = time.time() if now is None else now
    max_age = float(acc.options.get("max_age_s", STATUSLINE_MAX_AGE_S))
    conn = sqlite3.connect(path, timeout=5)
    try:
        rows = conn.execute(
            """SELECT w.window, w.used_pct, w.resets_at, w.ts, w.raw FROM account_windows w
               JOIN (SELECT window, max(ts) mts FROM account_windows WHERE account=? GROUP BY window) m
                 ON w.window = m.window AND w.ts = m.mts
               WHERE w.account=? ORDER BY w.id""", (acc.id, acc.id)).fetchall()
    except sqlite3.Error as e:
        raise RuntimeError(f"cannot read statusline windows: {e}") from None
    finally:
        conn.close()
    latest: dict[str, tuple] = {r[0]: r for r in rows}
    if not latest:
        raise RuntimeError("no statusline data yet: add `usage-poller statusline` as Claude Code's statusLine")
    def _ts(r):
        return dt.datetime.fromisoformat(r[3].replace("Z", "+00:00")).timestamp()
    newest = max(_ts(r) for r in latest.values())
    if now - newest > max_age:
        raise RuntimeError(f"statusline data is {int((now - newest) / 60)} min old (max_age_s={max_age:g}); "
                           "is a Claude Code session running?")
    out = []
    for name, r in latest.items():
        if newest - _ts(r) > max_age:
            continue
        try:
            raw = json.loads(r[4]) if r[4] else {}
        except ValueError:
            raw = {}
        raw = raw if isinstance(raw, dict) else {}
        out.append(AccountWindow(ts=r[3], window=name, used_pct=float(r[1]), resets_at=r[2], account=acc.id,
                                 raw={**raw, "replayed_from": "statusline"}))
    return out
