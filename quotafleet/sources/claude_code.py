"""Claude Code usage via ccusage, which reads the JSONL logs under <dir>/projects.

Options:
  dir            = "~/.claude"       folder that contains projects/ (several: list)
  timeout_s      = 120               how long the local ccusage run may take
  sync           = { host, key, remote_dir, timeout_s = 300 }
                   optional: rsync a remote machine's logs into dir first, then run ccusage here
  ssh_ccusage    = { host, key, port, dir, remote_cmd, login_shell = true, timeout_s = 180 }
                   alternative to sync: run `ccusage claude daily --json` ON the remote machine over ssh
                   (pinned `npx -y ccusage@VERSION`, or remote_cmd such as "node ~/ccusage/dist/index.js"),
                   so the logs never have to be copied. dir sets CLAUDE_CONFIG_DIR there.
"""
from __future__ import annotations

import os
import shlex

from ..config import expand
from .base import Source, run
from .ccusage import CCUSAGE_VERSION, ccusage_cmd, check_host, daily_args, parse_daily, run_remote  # noqa: F401 (re-exported)


class ClaudeCodeSource(Source):
    type = "claude_code"

    def dirs(self) -> list[str]:
        d = self.opts.get("dir", "~/.claude")
        return [expand(x) for x in (d if isinstance(d, list) else [d])]

    def sync(self) -> str | None:
        s = self.opts.get("sync")
        if not s:
            return None
        dest = os.path.join(self.dirs()[0], "projects") + "/"
        os.makedirs(dest, exist_ok=True)
        ssh = "ssh -o BatchMode=yes -o ConnectTimeout=8" + (f" -i {shlex.quote(expand(s['key']))}" if s.get("key") else "")
        try:
            check_host(s.get("host", ""))
            run(["rsync", "-a", "--prune-empty-dirs", "--include=*/", "--include=*.jsonl", "--exclude=*",
                 "-e", ssh, f"{s['host']}:{s.get('remote_dir', '.claude/projects/')}", dest],
                timeout=float(s.get("timeout_s", self.opts.get("sync_timeout_s", 300))))
        except Exception as e:
            return f"{self.device.id}: sync failed, using last copy: {e}"
        return None

    def collect(self, since_date: str):
        args = daily_args("claude", self.cfg.timezone, since_date, breakdown=True)
        remote = self.opts.get("ssh_ccusage")
        if remote:
            if self.opts.get("sync"):
                raise ValueError(f"{self.device.id}: use either sync or ssh_ccusage, not both")
            d = remote.get("dir")
            env = {"CLAUDE_CONFIG_DIR": ",".join(d) if isinstance(d, list) else d} if d else None
            out = run_remote(remote, args, env, timeout=float(remote.get("timeout_s", self.opts.get("timeout_s", 180))))
            return parse_daily(out, self.device.id, self.type)
        warns = [w for w in [self.sync()] if w]
        out = run(ccusage_cmd() + args, env={"CLAUDE_CONFIG_DIR": ",".join(self.dirs())},
                  timeout=float(self.opts.get("timeout_s", 120)))
        rows, w = parse_daily(out, self.device.id, self.type)
        return rows, warns + w
