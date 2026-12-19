"""`usage-poller init`: write a starter config for this machine.

    usage-poller init                     # a hub that collects this machine (asks a few questions)
    usage-poller init --hub --yes         # same, no questions, plus an ingest token so devices can push
    usage-poller init --agent http://hub.local:8787 --yes   # a device that pushes to a hub

Detects ~/.claude, ~/.hermes, ~/.codex and `hermes` on PATH. Never overwrites without --force.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import shutil
import socket
import sys
import tomllib
from typing import Callable
from zoneinfo import ZoneInfo

DEFAULT_PATH = "~/.config/usage-poller/config.toml"


def _s(v: str) -> str:
    """A TOML basic string (JSON string escapes are valid TOML)."""
    return json.dumps(v, ensure_ascii=False)


def _tilde(p: str) -> str:
    home = os.path.expanduser("~")
    return "~" + p[len(home):] if p == home or p.startswith(home + os.sep) else p


def detect_timezone() -> str:
    cands = [os.environ.get("TZ", "").lstrip(":")]
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            cands.append(link.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    try:
        with open("/etc/timezone") as f:
            cands.append(f.read().strip())
    except OSError:
        pass
    for c in cands:
        if c:
            try:
                ZoneInfo(c)
                return c
            except Exception:
                continue
    return "UTC"


def default_device_id() -> str:
    h = socket.gethostname().split(".")[0].lower()
    h = re.sub(r"[^a-z0-9_-]+", "-", h).strip("-")
    return h[:32] or "this-device"


def detect() -> dict:
    """What's installed on this machine."""
    def has(p):
        return os.path.isdir(os.path.expanduser(p))
    try:
        from .sources import SOURCES
        known = set(SOURCES)
    except Exception:
        known = {"claude_code", "hermes"}
    return {
        "claude": has("~/.claude"),
        "hermes_home": has("~/.hermes"),
        "codex": has("~/.codex"),
        "codex_supported": "ccusage_agent" in known,
        "hermes_bin": shutil.which("hermes"),
    }


def render(*, device_id: str, device_name: str, timezone: str, limit_usd: str | float, found: dict,
           hub: bool, agent_url: str | None, token: str | None) -> str:
    L = ["# usage-poller config, written by `usage-poller init` on " + dt.date.today().isoformat() + ".",
         "# Every option: docs/config.md in the usage-poller repo.", ""]
    L += ["[hub]",
          f"db = {_s('~/.local/share/usage-poller/usage.db')}",
          f"timezone = {_s(timezone)}",
          f"limit_usd = {limit_usd if isinstance(limit_usd, (int, float)) else _s(str(limit_usd))}"
          "    # weekly limit in API-equivalent $, or \"auto\"",
          f"listen = {_s('127.0.0.1:8787')}           # use 0.0.0.0:8787 to accept pushes from other machines"]
    if token and not agent_url:
        L.append(f"ingest_token = {_s(token)}")
    else:
        L.append("# ingest_token = \"...\"                   # set to let other devices push here")
    L.append("")
    if agent_url:
        L += ["# This machine pushes to a hub; the hub polls the account.",
              "[account]", 'source = "none"', ""]
    elif found.get("hermes_bin"):
        L += ["# The account whose limits /usage shows. Poll it from ONE machine only.",
              "[account]", 'id = "default"', 'source = "hermes"',
              f"hermes_bin = {_s(_tilde(found['hermes_bin']))}", ""]
    else:
        L += ["# No `hermes` on PATH: account % is off. Install Hermes and set source = \"hermes\".",
              "[account]", 'id = "default"', 'source = "none"', ""]
    L += ["[[devices]]", f"id = {_s(device_id)}", f"name = {_s(device_name)}"]
    if agent_url:
        L.append("remote = true")
    n = 0
    if found.get("claude"):
        L += ["  [[devices.sources]]", '  type = "claude_code"', '  dir = "~/.claude"']; n += 1
    if found.get("hermes_home"):
        L += ["  [[devices.sources]]", '  type = "hermes"', '  home = "~/.hermes"']; n += 1
    if found.get("codex"):
        if found.get("codex_supported"):
            L += ["  [[devices.sources]]", '  type = "ccusage_agent"', '  agent = "codex"',
                  '  env = { CODEX_HOME = "~/.codex" }']; n += 1
        else:
            L += ["  # ~/.codex found, but this version can't read Codex usage yet."]
    if not n:
        L += ["  # No logs found. Add a source, e.g.:", "  # [[devices.sources]]",
              '  # type = "claude_code"', '  # dir = "~/.claude"']
    L.append("")
    if not agent_url:
        L += ["# Another machine whose logs this hub copies over ssh+rsync:",
              "# [[devices]]", '# id = "pi"', '# name = "Raspberry Pi"',
              "#   [[devices.sources]]", '#   type = "claude_code"', '#   dir = "~/claude-logs/pi"',
              '#   sync = { host = "user@raspberrypi.local", key = "~/.ssh/id_ed25519", remote_dir = ".claude/projects/" }',
              ""]
    L += ["[alerts]", "thresholds = [50, 75, 90, 100]", 'notify = ["stdout"]', "forecast_warn_hours = 24", ""]
    if agent_url:
        L += ["[agent]", f"hub_url = {_s(agent_url)}", f"device = {_s(device_id)}", "days = 35",
              "account = false", "# token = \"<the hub's ingest_token>\"   # or env USAGE_POLLER_TOKEN", ""]
    return "\n".join(L)


def init(path: str | None = None, *, yes: bool = False, force: bool = False, hub: bool = False,
         agent_url: str | None = None, ask: Callable[[str], str] | None = None,
         out: Callable[[str], None] = print) -> int:
    target = os.path.abspath(os.path.expanduser(path or DEFAULT_PATH))
    if os.path.exists(target) and not force:
        out(f"{target} already exists; not touching it (use --force to overwrite).")
        return 1
    interactive = not yes and (ask is not None or sys.stdin.isatty())
    ask = ask or input

    def q(prompt: str, default: str) -> str:
        if not interactive:
            return default
        a = ask(f"{prompt} [{default}]: ").strip()
        return a or default

    found = detect()
    out("Found: " + (", ".join(k for k, label in [("~/.claude", "claude"), ("~/.hermes", "hermes_home"),
                                                     ("~/.codex", "codex"), ("hermes on PATH", "hermes_bin")]
                                if found.get(label)) or "nothing"))
    dev_id = q("Device id for this machine", default_device_id())
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", dev_id):
        out(f"bad device id {dev_id!r}: use letters, digits, - _ . (max 64)")
        return 2
    dev_name = q("Display name", dev_id)
    tz = q("Timezone (days are grouped in it)", detect_timezone())
    try:
        ZoneInfo(tz)
    except Exception:
        out(f"unknown timezone {tz!r}")
        return 2
    lim = q("Weekly limit in API-equivalent $ (or auto)", "auto")
    limit: str | float = "auto" if lim == "auto" else float(lim)
    token = secrets.token_urlsafe(32) if hub and not agent_url else None

    text = render(device_id=dev_id, device_name=dev_name, timezone=tz, limit_usd=limit, found=found,
                  hub=hub, agent_url=agent_url, token=token)
    from . import config
    config.load(data=tomllib.loads(text))   # never write something we can't read back

    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, target)
    out(f"Wrote {target}")

    cfg_flag = "" if target == os.path.abspath(os.path.expanduser(DEFAULT_PATH)) else f" --config {target}"
    up = f"usage-poller{cfg_flag}"
    if agent_url:
        steps = [f"Put the hub's ingest token in [agent] token (or export USAGE_POLLER_TOKEN).",
                 f"Add a [[devices]] entry with id = {dev_id!r} and remote = true to the hub's config.",
                 f"{up} push                 # test it",
                 f"{up} install push         # push every 5 minutes"]
    else:
        steps = [f"Review {target} (limit, extra devices).",
                 f"{up} poll                 # first snapshot",
                 f"{up} serve                # dashboard on http://127.0.0.1:8787",
                 f"{up} install poll         # poll every 5 minutes",
                 f"{up} install serve        # keep the dashboard running"]
        if token:
            steps.append("Pushing devices need the ingest_token from this file and listen = \"0.0.0.0:8787\" "
                         "(or a reverse proxy). Keep the token secret.")
    out("\nNext steps:\n" + "\n".join(f"  {i}. {s}" for i, s in enumerate(steps, 1)))
    return 0
