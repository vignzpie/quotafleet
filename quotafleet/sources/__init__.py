"""Usage sources. A source reads one kind of local log on one device and returns UsageDay rows.

To add one: subclass Source in a new module, set `type`, implement collect(), and register it in SOURCES.
"""
from __future__ import annotations

from .base import Source
from .ccusage_agent import CcusageAgentSource
from .claude_code import ClaudeCodeSource
from .hermes import HermesSource

SOURCES: dict[str, type[Source]] = {
    ClaudeCodeSource.type: ClaudeCodeSource,
    HermesSource.type: HermesSource,
    CcusageAgentSource.type: CcusageAgentSource,
}


def make(device, scfg, cfg) -> Source:
    try:
        cls = SOURCES[scfg.type]
    except KeyError:
        raise ValueError(f"unknown source type {scfg.type!r} on device {device.id!r}; known: {sorted(SOURCES)}")
    return cls(device, scfg.options, cfg)
