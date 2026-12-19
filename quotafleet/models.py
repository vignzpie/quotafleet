"""Plain data types shared by every module. Keep these stable: sources produce them,
db.py stores them, the server's ingest API accepts them as JSON (see to_dict/from_dict)."""
from __future__ import annotations

import dataclasses as dc
from typing import Any


@dc.dataclass
class UsageDay:
    """One device's usage from one source on one local calendar date (hub timezone)."""
    device: str              # device id from config, e.g. "mac"
    source: str              # e.g. "claude_code", "hermes:research", "codex"
    date: str                # YYYY-MM-DD in the hub's timezone
    cost_usd: float          # API-equivalent cost
    tokens: int = 0
    models: dict[str, float] = dc.field(default_factory=dict)  # model -> cost_usd
    sessions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return dc.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "UsageDay":
        return cls(**{f.name: d[f.name] for f in dc.fields(cls) if f.name in d})


@dc.dataclass
class AccountWindow:
    """One limit window reported by Anthropic for the whole account at one moment."""
    ts: str                  # ISO-8601 UTC, when it was fetched
    window: str              # "week", "week_fable", "week_opus", "five_hour", ...
    used_pct: float          # 0..100 (can exceed 100 after a mid-week reset)
    resets_at: str | None    # ISO-8601
    account: str = "default"
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return dc.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AccountWindow":
        return cls(**{f.name: d[f.name] for f in dc.fields(cls) if f.name in d})


@dc.dataclass
class PollRun:
    """What one poll concluded: account-wide % vs what we can see locally."""
    ts: str
    account: str
    week_start: str | None       # ISO-8601 UTC of the weekly reset that began this week
    resets_at: str | None
    account_pct: float | None    # from Anthropic ("week" window)
    local_usd: float             # sum of known devices' usage since week_start
    limit_usd: float             # limit used for the conversion (configured or calibrated)
    local_pct: float
    other_pct: float | None      # account_pct - local_pct (other devices + web)
    by_device: dict[str, float] = dc.field(default_factory=dict)   # device -> usd this week
    errors: list[str] = dc.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dc.asdict(self)
