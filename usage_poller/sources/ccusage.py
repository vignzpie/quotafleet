"""Shared helpers for sources that shell out to ccusage (https://github.com/ryoppippi/ccusage).

ccusage's `daily --json` output differs a little per agent, so parse_daily() accepts all shapes seen:
  {"daily": [{"date": "2026-12-19", "totalCost": 1.2, "totalTokens": 9, "modelBreakdowns": [{"modelName", "cost"}]}]}
  {"daily": [{"date": "2026-03-25", "costUSD": 0.11, "totalTokens": 9, "models": {"gpt-5.4": {...}}}]}
  rows keyed "period" instead of "date", or a top-level list other than "daily".
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shlex
import shutil

from ..config import expand
from ..models import UsageDay
from .base import run

CCUSAGE_VERSION = "20.1.3"
HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]


def ccusage_cmd() -> list[str]:
    """Local ccusage: ./node_modules/.bin/ccusage, then $PATH, then a pinned npx."""
    local = os.path.join(HERE, "node_modules", ".bin", "ccusage")
    if os.path.exists(local):
        return [local]
    if shutil.which("ccusage"):
        return ["ccusage"]
    return ["npx", "-y", f"ccusage@{CCUSAGE_VERSION}"]


def daily_args(agent: str, timezone: str, since_date: str, breakdown: bool = False) -> list[str]:
    args = [agent, "daily", "--json", "--offline"]
    if breakdown:
        args.append("--breakdown")
    return args + ["--timezone", timezone, "--since", since_date.replace("-", "")]


def _num(*vals) -> float:
    for v in vals:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return 0.0


def _date(s) -> str | None:
    """Normalise a ccusage date/period to YYYY-MM-DD (None if it isn't a day)."""
    if not isinstance(s, str):
        return None
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%b %d, %Y", "%B %d, %Y", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    try:
        return dt.date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        return None


def _rows(d) -> list:
    if isinstance(d, list):
        return d
    if not isinstance(d, dict):
        return []
    for key in ("daily", "data", "rows", "days"):
        if isinstance(d.get(key), list):
            return d[key]
    return next((v for k, v in d.items() if isinstance(v, list) and k != "totals"), [])


def _models(r: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for m in r.get("modelBreakdowns") or r.get("breakdown") or []:
        if isinstance(m, dict):
            name = m.get("modelName") or m.get("model") or "?"
            out[name] = round(out.get(name, 0) + _num(m.get("cost"), m.get("costUSD"), m.get("totalCost")), 4)
    models = r.get("models")
    if isinstance(models, dict):
        for name, m in models.items():
            m = m if isinstance(m, dict) else {}
            out[name] = round(out.get(name, 0) + _num(m.get("cost"), m.get("costUSD"), m.get("totalCost")), 4)
    elif isinstance(models, list) and not out:
        for name in models:
            if isinstance(name, str):
                out[name] = 0.0
    if not out:
        for name in r.get("modelsUsed") or []:
            out[name] = 0.0
    return out


def parse_daily(out: str, device: str, source: str) -> tuple[list[UsageDay], list[str]]:
    """Turn ccusage `daily --json` stdout into UsageDay rows (plus warnings for rows it couldn't read)."""
    if not out.strip():
        return [], []
    rows, warns = [], []
    for r in _rows(json.loads(out)):
        if not isinstance(r, dict):
            continue
        date = _date(r.get("date") or r.get("period") or r.get("day"))
        if not date:
            warns.append(f"{source}: skipped a row without a usable date: {str(r.get('date') or r.get('period'))[:40]}")
            continue
        cost = _num(r.get("totalCost"), r.get("costUSD"), r.get("cost"))
        tokens = int(_num(r.get("totalTokens")) or sum(_num(r.get(k)) for k in (
            "inputTokens", "outputTokens", "cacheCreationTokens", "cacheReadTokens")))
        rows.append(UsageDay(device=device, source=source, date=date, cost_usd=round(cost, 4), tokens=tokens,
                             models=_models(r), sessions=int(_num(r.get("sessionCount"), r.get("sessions")))))
    return rows, warns


def _remote_quote(v: str) -> str:
    """Quote for the remote shell, but let a leading ~/ mean the remote $HOME."""
    if v.startswith("~/"):
        return '"$HOME"/' + shlex.quote(v[2:])
    return shlex.quote(v)


def ssh_command(spec: dict, remote_args: list[str], remote_env: dict | None = None) -> list[str]:
    """Build `ssh host <ccusage ...>` so ccusage runs on the remote machine.

    spec: {host (required), key, port, remote_cmd (e.g. "node ~/ccusage/dist/index.js"; default: pinned npx),
           login_shell (default true: run through `sh -lc` so ~/.profile PATH, e.g. nvm, applies)}
    """
    if not spec.get("host"):
        raise ValueError("ssh_ccusage needs a host")
    check_host(spec["host"])
    prefix = spec.get("remote_cmd") or f"npx -y ccusage@{spec.get('version', CCUSAGE_VERSION)}"
    remote = prefix + " " + " ".join(shlex.quote(a) for a in remote_args)
    if remote_env:
        remote = " ".join(f"{k}={_remote_quote(str(v))}" for k, v in remote_env.items()) + " " + remote
    if spec.get("login_shell", True):
        remote = "sh -lc " + shlex.quote(remote)
    cmd = ["ssh", *SSH_OPTS]
    if spec.get("key"):
        cmd += ["-i", expand(spec["key"])]
    if spec.get("port"):
        cmd += ["-p", str(spec["port"])]
    return cmd + [spec["host"], remote]


def check_host(host: str) -> str:
    """Reject hosts that ssh/rsync would read as options (e.g. "-oProxyCommand=...")."""
    if not host or host.startswith("-") or any(c.isspace() for c in host):
        raise ValueError(f"invalid ssh host {host!r}")
    return host


def run_remote(spec: dict, remote_args: list[str], remote_env: dict | None = None, timeout: float = 180) -> str:
    return run(ssh_command(spec, remote_args, remote_env), timeout=timeout)
