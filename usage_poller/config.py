"""Config: one TOML file describes the hub (where the SQLite DB lives) and every device.

Lookup order: --config PATH, $USAGE_POLLER_CONFIG, ./config.toml, ~/.config/usage-poller/config.toml.
See config.example.toml for every option.
"""
from __future__ import annotations

import dataclasses as dc
import os
import tomllib
from typing import Any
from zoneinfo import ZoneInfo


def expand(p: str | None) -> str | None:
    return os.path.expandvars(os.path.expanduser(p)) if p else p


@dc.dataclass
class SourceCfg:
    type: str                      # "claude_code" | "hermes" | "codex" | ...
    options: dict[str, Any]        # everything else from the TOML table


@dc.dataclass
class DeviceCfg:
    id: str
    name: str
    sources: list[SourceCfg]
    remote: bool = False           # true: this device pushes to the hub itself (agent mode); hub doesn't collect it


@dc.dataclass
class AccountCfg:
    id: str = "default"
    source: str = "hermes"         # "hermes" (hermes usage --json) | "oauth" (call the endpoint directly) | "none"
    options: dict[str, Any] = dc.field(default_factory=dict)


@dc.dataclass
class AlertsCfg:
    thresholds: list[float] = dc.field(default_factory=lambda: [50, 75, 90, 100])
    notify: list[str] = dc.field(default_factory=lambda: ["stdout"])  # stdout | macos | ntfy:<topic> | webhook:<url>
    forecast_warn_hours: float = 24  # warn if forecast says you'll hit 100% within this many hours of now


@dc.dataclass
class Config:
    path: str | None
    db: str
    timezone: str
    limit_usd: float | str          # number, or "auto" (use calibrated estimate, falling back to default_limit_usd)
    default_limit_usd: float
    listen: str
    ingest_token: str | None
    hub_url: str | None             # agent mode: where to push
    this_device: str | None         # agent mode: which [[devices]] entry this machine is
    accounts: list[AccountCfg]
    devices: list[DeviceCfg]
    alerts: AlertsCfg
    raw: dict[str, Any]

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def device(self, dev_id: str) -> DeviceCfg:
        for d in self.devices:
            if d.id == dev_id:
                return d
        raise KeyError(f"no device {dev_id!r} in config")


def _source(t: dict[str, Any]) -> SourceCfg:
    t = dict(t)
    typ = t.pop("type")
    return SourceCfg(type=typ, options=t)


def find_config(path: str | None = None) -> str | None:
    if path:  # an explicit path never falls back to another file
        return expand(path) if os.path.exists(expand(path)) else None
    for p in [os.environ.get("USAGE_POLLER_CONFIG"), "config.toml", "~/.config/usage-poller/config.toml"]:
        if p and os.path.exists(expand(p)):
            return expand(p)
    return None


def load(path: str | None = None, data: dict[str, Any] | None = None) -> Config:
    """Load from a file, or from an already-parsed dict (tests)."""
    found = None
    if data is None:
        found = find_config(path)
        if not found:
            raise FileNotFoundError("no config found; run `usage-poller init` or copy config.example.toml to config.toml")
        with open(found, "rb") as f:
            data = tomllib.load(f)
    hub = data.get("hub", {})
    limit = hub.get("limit_usd", 1950)
    accounts = []
    acc = data.get("account", data.get("accounts", []))
    for a in ([acc] if isinstance(acc, dict) else acc) or [{}]:
        a = dict(a)
        accounts.append(AccountCfg(id=a.pop("id", "default"), source=a.pop("source", "hermes"), options=a))
    devices = []
    for d in data.get("devices", []):
        devices.append(DeviceCfg(id=d["id"], name=d.get("name", d["id"]),
                                 sources=[_source(s) for s in d.get("sources", [])],
                                 remote=bool(d.get("remote", False))))
    al = data.get("alerts", {})
    agent = data.get("agent", {})
    return Config(
        path=found,
        db=expand(hub.get("db", "~/.local/share/usage-poller/usage.db")),
        timezone=hub.get("timezone", "UTC"),
        limit_usd=limit,
        default_limit_usd=float(hub.get("default_limit_usd", 1950 if limit == "auto" else limit)),
        listen=hub.get("listen", "127.0.0.1:8787"),
        ingest_token=hub.get("ingest_token") or os.environ.get("USAGE_POLLER_TOKEN") or None,
        hub_url=agent.get("hub_url"),
        this_device=agent.get("device"),
        accounts=accounts,
        devices=devices,
        alerts=AlertsCfg(**{k: v for k, v in al.items() if k in {f.name for f in dc.fields(AlertsCfg)}}),
        raw=data,
    )
