"""Install/uninstall the background job (launchd on macOS, systemd user timer on Linux). (Stub.)"""
from __future__ import annotations


def install(cfg, command: str, interval_s: int = 300) -> str:
    raise NotImplementedError


def uninstall(cfg, command: str) -> str:
    raise NotImplementedError
