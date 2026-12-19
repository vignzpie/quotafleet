"""Any other coding agent ccusage understands (codex, opencode, gemini, amp, copilot, ...).

Runs `ccusage <agent> daily --json --offline --timezone TZ --since YYYYMMDD` and stores one row per
local date under source = the agent name (or `name`).

Options:
  agent       = "codex"                      required: the ccusage sub-command
  name        = "codex"                      optional: source name stored in the DB (default: agent)
  env         = { CODEX_HOME = "~/.codex" }  optional: extra environment (values get ~ expanded)
  timeout_s   = 120
  ssh_ccusage = { host, key, port, remote_cmd, env, login_shell = true, timeout_s = 180 }
                optional: run ccusage on a remote machine over ssh instead
"""
from __future__ import annotations

import re

from ..config import expand
from .base import Source, run
from .ccusage import ccusage_cmd, daily_args, parse_daily, run_remote

AGENT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class CcusageAgentSource(Source):
    type = "ccusage_agent"

    def __init__(self, device, options: dict, cfg):
        super().__init__(device, options, cfg)
        agent = str(options.get("agent") or "").strip()
        if not AGENT_RE.match(agent):
            raise ValueError(f"ccusage_agent on device {device.id!r} needs agent = \"codex\" (or opencode, gemini, ...)")
        if agent == "claude":
            raise ValueError("use type = \"claude_code\" for Claude Code; ccusage_agent is for other agents")
        self.agent = agent
        self.name = str(options.get("name") or agent)

    def collect(self, since_date: str):
        args = daily_args(self.agent, self.cfg.timezone, since_date)
        remote = self.opts.get("ssh_ccusage")
        if remote:
            out = run_remote(remote, args, remote.get("env") or None,
                             timeout=float(remote.get("timeout_s", self.opts.get("timeout_s", 180))))
        else:
            env = {k: expand(str(v)) for k, v in (self.opts.get("env") or {}).items()}
            out = run(ccusage_cmd() + args, env=env, timeout=float(self.opts.get("timeout_s", 120)))
        return parse_daily(out, self.device.id, self.name)
