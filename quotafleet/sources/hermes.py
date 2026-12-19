"""Hermes agent usage, read from each profile's state.db (opened read-only).

Options:
  home = "~/.hermes"     reads <home>/state.db (profile "default") and <home>/profiles/*/state.db
"""
from __future__ import annotations

import collections
import datetime as dt
import glob
import os
import sqlite3

from ..config import expand
from ..models import UsageDay
from .base import Source


class HermesSource(Source):
    type = "hermes"

    def dbs(self) -> dict[str, str]:
        home = expand(self.opts.get("home", "~/.hermes"))
        out = {"default": f"{home}/state.db"}
        for p in sorted(glob.glob(f"{home}/profiles/*/state.db")):
            out[p.split("/")[-2]] = p
        return {k: v for k, v in out.items() if os.path.exists(v)}

    def collect(self, since_date: str):
        rows, warns = [], []
        for prof, path in self.dbs().items():
            try:
                con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                data = con.execute("SELECT started_at, coalesce(estimated_cost_usd,0), "
                                   "coalesce(input_tokens,0)+coalesce(output_tokens,0)+coalesce(cache_read_tokens,0)+coalesce(cache_write_tokens,0), "
                                   "coalesce(model,'?') FROM sessions WHERE started_at IS NOT NULL").fetchall()
                con.close()
            except sqlite3.Error as e:
                warns.append(f"hermes {prof}: {e}")
                continue
            agg = collections.defaultdict(lambda: [0.0, 0, 0, collections.Counter()])
            for started, cost, toks, model in data:
                d = dt.datetime.fromtimestamp(float(started), self.cfg.tz).date().isoformat()
                if d < since_date or (cost == 0 and toks == 0):
                    continue
                a = agg[d]; a[0] += cost; a[1] += toks; a[2] += 1; a[3][model] += cost
            for d, (c, t, n, m) in agg.items():
                rows.append(UsageDay(device=self.device.id, source=f"hermes:{prof}", date=d, cost_usd=round(c, 4),
                                     tokens=t, sessions=n, models={k: round(v, 4) for k, v in m.items()}))
        return rows, warns
