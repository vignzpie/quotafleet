"""Install/uninstall a background job: launchd on macOS, a systemd --user unit (+ timer) on Linux.

    usage-poller install poll  [--interval 300] [--dry-run]
    usage-poller install serve                  [--dry-run]
    usage-poller install push  [--interval 300] [--dry-run]

Jobs run `<this python> -m usage_poller --config <abs path> <what>`.
macOS label: io.github.usage-poller.<what>   (never touches any other launchd job)
Linux units:  usage-poller-<what>.service / .timer in ~/.config/systemd/user
Logs:         ~/.local/state/usage-poller/<what>.log
"""
from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import subprocess
import sys

WHATS = ("poll", "serve", "push")
LABEL_PREFIX = "io.github.usage-poller"
UNIT_PREFIX = "usage-poller"
BASE_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
MIN_INTERVAL = 60
# The dir that contains the usage_poller package: works from a git checkout and from site-packages.
PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def _check(what: str) -> None:
    if what not in WHATS:
        raise ValueError(f"what must be one of {WHATS}, not {what!r}")


def _platform(platform: str | None) -> str:
    p = platform or sys.platform
    if p == "darwin":
        return "darwin"
    if p.startswith("linux"):
        return "linux"
    raise RuntimeError(f"no service support for {p!r}; run `usage-poller {{poll,push}}` from cron instead")


def _config_path(cfg, config_path: str | None) -> str:
    p = config_path or getattr(cfg, "path", None)
    if not p:
        raise ValueError("the job needs a config file; pass --config PATH")
    return os.path.abspath(os.path.expanduser(p))


def log_path(what: str) -> str:
    return os.path.expanduser(f"~/.local/state/usage-poller/{what}.log")


def job_path() -> list[str]:
    """PATH for the job: dirs of node/npx/hermes found now, this python, then the usual system dirs."""
    dirs = []
    for exe in ("node", "npx", "hermes"):
        found = shutil.which(exe)
        if found:
            dirs.append(os.path.dirname(found))
    dirs.append(os.path.dirname(sys.executable))
    dirs += BASE_PATH
    out = []
    for d in dirs:
        if d and d not in out:
            out.append(d)
    return out


def program_args(cfg, what: str, config_path: str | None = None) -> list[str]:
    return [sys.executable, "-m", "usage_poller", "--config", _config_path(cfg, config_path), what]


# ---------- macOS ----------

def label(what: str) -> str:
    return f"{LABEL_PREFIX}.{what}"


def plist_path(what: str) -> str:
    return os.path.expanduser(f"~/Library/LaunchAgents/{label(what)}.plist")


def plist_bytes(cfg, what: str, interval_s: int = 300, config_path: str | None = None) -> bytes:
    log = log_path(what)
    d = {
        "Label": label(what),
        "ProgramArguments": program_args(cfg, what, config_path),
        "EnvironmentVariables": {"PATH": ":".join(job_path()), "PYTHONPATH": PKG_ROOT,
                                 "PYTHONUNBUFFERED": "1"},
        "WorkingDirectory": PKG_ROOT,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "RunAtLoad": True,
        "ProcessType": "Background",
    }
    if what == "serve":
        d["KeepAlive"] = True
        d["ThrottleInterval"] = 30
    else:
        d["StartInterval"] = int(interval_s)
    return plistlib.dumps(d)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _install_launchd(cfg, what, interval_s, config_path, dry_run) -> str:
    path, body = plist_path(what), plist_bytes(cfg, what, interval_s, config_path)
    target = f"{_domain()}/{label(what)}"
    bootout = ["launchctl", "bootout", target]
    bootstrap = ["launchctl", "bootstrap", _domain(), path]
    if dry_run:
        return "\n".join([f"# would write {path}", body.decode().rstrip(), "",
                          "# would run (bootout only if already loaded):",
                          shlex.join(bootout), shlex.join(bootstrap)])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(os.path.dirname(log_path(what)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(body)
    if _run(["launchctl", "print", target], check=False).returncode == 0:
        _run(bootout, check=False)
    r = _run(bootstrap, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed: {r.stderr.strip()}")
    return f"installed {label(what)} -> {path}\nlogs: {log_path(what)}"


def _uninstall_launchd(what, dry_run) -> str:
    path, target = plist_path(what), f"{_domain()}/{label(what)}"
    cmd = ["launchctl", "bootout", target]
    if dry_run:
        return f"# would run: {shlex.join(cmd)}\n# would remove {path}"
    _run(cmd, check=False)
    if os.path.exists(path):
        os.remove(path)
    return f"removed {label(what)}"


# ---------- Linux ----------

def unit_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user")


def unit_name(what: str, kind: str = "service") -> str:
    return f"{UNIT_PREFIX}-{what}.{kind}"


def _q(s: str) -> str:
    """Quote one word for a systemd unit line: escape % specifiers and $ expansion, quote if needed."""
    s = s.replace("%", "%%").replace("$", "$$")
    if s and all(c.isalnum() or c in "/._-:=+,@~" for c in s):
        return s
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def systemd_units(cfg, what: str, interval_s: int = 300, config_path: str | None = None) -> dict[str, str]:
    log = log_path(what)
    serve = what == "serve"
    svc = "\n".join([
        "[Unit]",
        f"Description=usage-poller {what}",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple" if serve else "Type=oneshot",
        "ExecStart=" + " ".join(_q(a) for a in program_args(cfg, what, config_path)),
        "WorkingDirectory=" + PKG_ROOT.replace("%", "%%"),
        f"Environment={_q('PATH=' + ':'.join(job_path()))}",
        f"Environment={_q('PYTHONPATH=' + PKG_ROOT)}",
        "Environment=PYTHONUNBUFFERED=1",
        "StandardOutput=append:" + log.replace("%", "%%"),
        "StandardError=append:" + log.replace("%", "%%"),
        *(["Restart=always", "RestartSec=10"] if serve else []),
        "",
        *(["[Install]", "WantedBy=default.target", ""] if serve else []),
    ])
    units = {unit_name(what): svc}
    if not serve:
        units[unit_name(what, "timer")] = "\n".join([
            "[Unit]",
            f"Description=usage-poller {what} every {int(interval_s)}s",
            "",
            "[Timer]",
            "OnBootSec=1min",
            f"OnUnitActiveSec={int(interval_s)}s",
            f"Unit={unit_name(what)}",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ])
    return units


def _systemd_cmds(what: str, enable: bool) -> list[list[str]]:
    unit = unit_name(what) if what == "serve" else unit_name(what, "timer")
    if enable:
        return [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", unit]]
    return [["systemctl", "--user", "disable", "--now", unit]]


def _install_systemd(cfg, what, interval_s, config_path, dry_run) -> str:
    units = systemd_units(cfg, what, interval_s, config_path)
    cmds = _systemd_cmds(what, True)
    hint = "# to keep it running while you're logged out: loginctl enable-linger $USER"
    if dry_run:
        parts = []
        for name, body in units.items():
            parts += [f"# would write {os.path.join(unit_dir(), name)}", body.rstrip(), ""]
        return "\n".join(parts + ["# would run:"] + [shlex.join(c) for c in cmds] + [hint])
    os.makedirs(unit_dir(), exist_ok=True)
    os.makedirs(os.path.dirname(log_path(what)), exist_ok=True)
    for name, body in units.items():
        with open(os.path.join(unit_dir(), name), "w") as f:
            f.write(body)
    for c in cmds:
        r = _run(c, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"{shlex.join(c)} failed: {r.stderr.strip()}")
    return f"installed {', '.join(units)} in {unit_dir()}\nlogs: {log_path(what)}\n{hint}"


def _uninstall_systemd(what, dry_run) -> str:
    names = [unit_name(what)] + ([] if what == "serve" else [unit_name(what, "timer")])
    cmds = _systemd_cmds(what, False)
    if dry_run:
        return "\n".join([f"# would run: {shlex.join(c)}" for c in cmds]
                         + [f"# would remove {os.path.join(unit_dir(), n)}" for n in names]
                         + ["# would run: systemctl --user daemon-reload"])
    for c in cmds:
        _run(c, check=False)
    for n in names:
        p = os.path.join(unit_dir(), n)
        if os.path.exists(p):
            os.remove(p)
    _run(["systemctl", "--user", "daemon-reload"], check=False)
    return f"removed {', '.join(names)}"


# ---------- public ----------

def install(cfg, what: str, interval_s: int = 300, dry_run: bool = False,
            platform: str | None = None, config_path: str | None = None) -> str:
    _check(what)
    if what != "serve" and int(interval_s) < MIN_INTERVAL:
        raise ValueError(f"interval must be at least {MIN_INTERVAL}s")
    if _platform(platform) == "darwin":
        return _install_launchd(cfg, what, interval_s, config_path, dry_run)
    return _install_systemd(cfg, what, interval_s, config_path, dry_run)


def uninstall(cfg, what: str, dry_run: bool = False, platform: str | None = None) -> str:
    _check(what)
    if _platform(platform) == "darwin":
        return _uninstall_launchd(what, dry_run)
    return _uninstall_systemd(what, dry_run)
