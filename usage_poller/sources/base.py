from __future__ import annotations

import os
import subprocess

from ..models import UsageDay


class Source:
    type = "base"

    def __init__(self, device, options: dict, cfg):
        self.device = device      # DeviceCfg
        self.opts = options       # the source's TOML table minus "type"
        self.cfg = cfg            # Config (cfg.tz, cfg.timezone, ...)

    def collect(self, since_date: str) -> tuple[list[UsageDay], list[str]]:
        """Return (rows from since_date inclusive, by local date in cfg.timezone; warnings)."""
        raise NotImplementedError


def run(cmd: list[str], env: dict | None = None, timeout: float = 120) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env={**os.environ, **(env or {})})
    if p.returncode != 0:
        raise RuntimeError(f"{os.path.basename(cmd[0])} exited {p.returncode}: {p.stderr.strip()[-300:]}")
    return p.stdout
