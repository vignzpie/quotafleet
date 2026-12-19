"""Claude Code usage via ccusage, which reads the JSONL logs under <dir>/projects.

Options:
  dir   = "~/.claude"            folder that contains projects/ (several: list)
  sync  = { host, key, remote_dir }   optional: rsync a remote machine's logs into dir first
"""
from __future__ import annotations

import json
import os
import shutil

from ..config import expand
from ..models import UsageDay
from .base import Source, run

CCUSAGE_VERSION = "20.1.3"
HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def ccusage_cmd() -> list[str]:
    local = os.path.join(HERE, "node_modules", ".bin", "ccusage")
    if os.path.exists(local):
        return [local]
    if shutil.which("ccusage"):
        return ["ccusage"]
    return ["npx", "-y", f"ccusage@{CCUSAGE_VERSION}"]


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
        ssh = "ssh -o BatchMode=yes -o ConnectTimeout=8" + (f" -i {expand(s['key'])}" if s.get("key") else "")
        try:
            run(["rsync", "-a", "--prune-empty-dirs", "--include=*/", "--include=*.jsonl", "--exclude=*",
                 "-e", ssh, f"{s['host']}:{s.get('remote_dir', '.claude/projects/')}", dest], timeout=300)
        except Exception as e:
            return f"{self.device.id}: sync failed, using last copy: {e}"
        return None

    def collect(self, since_date: str):
        warns = [w for w in [self.sync()] if w]
        out = run(ccusage_cmd() + ["claude", "daily", "--json", "--offline", "--breakdown",
                                   "--timezone", self.cfg.timezone, "--since", since_date.replace("-", "")],
                  env={"CLAUDE_CONFIG_DIR": ",".join(self.dirs())})
        rows = []
        for r in (json.loads(out).get("daily", []) if out.strip() else []):
            models = {m.get("modelName", "?"): round(m.get("cost", 0), 4) for m in r.get("modelBreakdowns", [])}
            rows.append(UsageDay(device=self.device.id, source=self.type, date=r["date"],
                                 cost_usd=round(r.get("totalCost", 0), 4), tokens=int(r.get("totalTokens", 0)),
                                 models=models))
        return rows, warns
