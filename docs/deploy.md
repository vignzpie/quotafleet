# Deploying usage-poller

Four common setups, from simplest to most involved. Whichever you pick, **exactly one machine
polls the account** (the *hub*); every other machine is either collected by the hub or pushes to it.

- [Install](#install)
- [1. Single machine](#1-single-machine)
- [2. A hub on a Raspberry Pi or home server, laptops pushing](#2-a-hub-on-a-raspberry-pi-or-home-server-laptops-pushing)
- [3. Docker](#3-docker)
- [Reverse proxy and TLS](#reverse-proxy-and-tls)
- [Backups](#backups)
- [Upgrading](#upgrading)

## Install

Python 3.11+ and nothing else from PyPI. `node` is needed on any machine that runs ccusage
(the `claude_code` and `ccusage_agent` sources).

```bash
pipx install git+https://github.com/<owner>/usage-poller        # recommended: isolated, on PATH
# or
pip install git+https://github.com/<owner>/usage-poller
# or, from a checkout
git clone https://github.com/<owner>/usage-poller && cd usage-poller && pip install .
```

**ccusage** is found in this order: `node_modules/.bin/ccusage` next to the package (only in a
checkout after `npm ci`), then `ccusage` on `PATH` (`npm i -g ccusage`), then
`npx -y ccusage@<pinned version>`. With a pip/pipx install the first never applies, so either
install ccusage globally or let `npx` fetch the pinned version on first use (needs network once).

Background jobs run the same Python that ran `usage-poller install`, so install with the
interpreter you intend to keep (pipx's venv is fine).

## 1. Single machine

Everything on one laptop or desktop: it polls the account, reads its own `~/.claude`, and serves
the dashboard on localhost.

```bash
usage-poller init            # detects ~/.claude, ~/.hermes, ~/.codex; writes ~/.config/usage-poller/config.toml
usage-poller poll            # first snapshot (an empty DB backfills 90 days of local usage)
usage-poller install poll    # every 5 minutes
usage-poller install serve   # dashboard at http://127.0.0.1:8787, restarted if it dies
```

- **macOS**: launchd agents `io.github.usage-poller.poll` / `.serve` in `~/Library/LaunchAgents`.
- **Linux**: systemd user units `usage-poller-poll.service` + `.timer` and `usage-poller-serve.service`
  in `~/.config/systemd/user`. Logs: `~/.local/state/usage-poller/<job>.log`.
- Add `--dry-run` to see the exact files and commands first; `usage-poller uninstall <job>` removes them.
- Elsewhere (or if you prefer cron): `*/5 * * * * usage-poller poll >> ~/usage-poller.log 2>&1`.

## 2. A hub on a Raspberry Pi or home server, laptops pushing

A small always-on box (here called `pi`) is the hub: it holds the database, polls the account and
serves the dashboard. Laptops push their own daily totals whenever they're online.

```
 laptop ──push (HTTPS, Bearer token)──►  pi: poll (timer) + serve + usage.db
 desktop ─push──────────────────────────►
```

**On the hub:**

```bash
pipx install git+https://github.com/<owner>/usage-poller
usage-poller init --hub          # also generates [hub] ingest_token
```

Edit `~/.config/usage-poller/config.toml`:

```toml
[hub]
timezone = "America/New_York"
listen = "127.0.0.1:8787"        # keep it on loopback behind a reverse proxy (below),
                                 # or "0.0.0.0:8787" on a trusted LAN/VPN only
[account]
source = "oauth"                 # needs Claude Code logged in on the hub; see "Account source" below

[[devices]]
id = "laptop"
name = "Laptop"
remote = true                    # pushes; the hub never tries to collect it
```

```bash
usage-poller install poll
usage-poller install serve
loginctl enable-linger "$USER"   # Linux: keep user services running without a login session
```

**On each laptop:**

```bash
pipx install git+https://github.com/<owner>/usage-poller
usage-poller init --agent https://usage.example.net   # your hub's URL
# put the hub's ingest token in [agent] token (or export USAGE_POLLER_TOKEN)
usage-poller push                # test once
usage-poller install push        # every 5 minutes
```

Pushes that fail (laptop offline, hub rebooting) are spooled under
`~/.local/state/usage-poller/spool/` and sent next time. Every push re-sends the last 35 days and
the hub upserts, so nothing is double-counted.

**Account source.** Pick one machine to read the account %:

- the hub itself with `source = "oauth"` (Claude Code logged in there) or `"hermes"`;
- or a laptop: set `[agent] account = true` there so it pushes the account windows, and set
  `[account] source = "statusline"` on the hub, which then uses the latest stored windows
  without any network call. The same works for windows recorded by `usage-poller statusline`.

If the hub can reach a machine over ssh, it can *collect* it instead of the machine pushing
(rsync the logs, or run ccusage remotely); see the README's *Multi-device setups*.

## 3. Docker

The image runs the hub: `usage-poller serve` plus a loop that runs `usage-poller poll` every
`POLL_INTERVAL` seconds. It contains node and a pinned ccusage, so the `claude_code` source works
on a mounted `~/.claude`.

```bash
git clone https://github.com/<owner>/usage-poller && cd usage-poller
cp config.example.toml config.toml      # then edit it, see below
docker compose up -d --build
open http://127.0.0.1:8787              # or xdg-open
```

What `compose.yaml` sets up:

| Thing | Where |
|---|---|
| Config | `./config.toml` → `/config/config.toml` (read-only) |
| Claude Code logs | `~/.claude` → `/home/app/.claude` (read-only) |
| Database | named volume `usage-data` → `/home/app/.local/share/usage-poller` (the default `[hub] db`) |
| Dashboard | `127.0.0.1:8787` on the host (`USAGE_POLLER_PORT` to change) |
| Env | `POLL_INTERVAL` (default 300; `0` = serve only), `LISTEN` (default `0.0.0.0:8787` inside the container), `USAGE_POLLER_TOKEN` (ingest token) |

A minimal container config:

```toml
[hub]
timezone = "America/New_York"
limit_usd = "auto"
# leave db unset: the default path is on the volume

[account]
source = "statusline"   # or "none"; see below

[[devices]]
id = "server"
  [[devices.sources]]
  type = "claude_code"
  dir = "~/.claude"

[[devices]]
id = "laptop"
remote = true
```

**Account sources in a container.** `oauth` and `hermes` need credentials that live on the host
(the Claude Code login in the macOS Keychain or `~/.claude/.credentials.json`, or a Hermes
install). Don't copy them into the image. Instead use:

- `source = "statusline"`: the container reads account windows that something else stored, for
  example a laptop pushing with `[agent] account = true`, as in setup 2;
- `source = "none"`: local usage only; the dashboard shows known devices without the account %.

**Other things to know:**

- The image runs as uid 1000. If `~/.claude` on a Linux host belongs to another uid, build with
  `APP_UID=$(id -u) APP_GID=$(id -g) docker compose build`.
- Run any command in the container: `docker compose run --rm usage-poller export --format csv`,
  or `docker compose exec usage-poller usage-poller-entrypoint report`.
- To accept pushes, set an ingest token and put a TLS reverse proxy in front (below); the compose
  file publishes on the host's loopback only on purpose.
- Keep the database on a local volume. SQLite in WAL mode over a network filesystem, or a Docker
  Desktop bind mount shared with host processes, can corrupt it or lose writes.
- Build without compose: `docker build -t usage-poller .`, then
  `docker run -d -p 127.0.0.1:8787:8787 -v "$PWD/config.toml:/config/config.toml:ro" -v "$HOME/.claude:/home/app/.claude:ro" -v usage-data:/home/app/.local/share/usage-poller usage-poller`.

## Reverse proxy and TLS

`usage-poller serve` speaks plain HTTP and binds to `127.0.0.1:8787` by default. To reach it from
other machines, keep it on loopback and put a reverse proxy with TLS in front, or use a private
network such as WireGuard or Tailscale.

- Set `[hub] read_token` if anyone besides you can reach the dashboard; every request except
  `/healthz` then needs it.
- The ingest token authorizes writes. Only send it over HTTPS or a private network.
- Pushes are small; no special proxy tuning is needed.

Caddy (gets a certificate automatically):

```caddy
usage.example.net {
    reverse_proxy 127.0.0.1:8787
}
```

nginx:

```nginx
server {
    listen 443 ssl;
    server_name usage.example.net;
    ssl_certificate     /etc/letsencrypt/live/usage.example.net/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/usage.example.net/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Then point agents at `https://usage.example.net` (`usage-poller init --agent https://usage.example.net`).

## Backups

Everything is in one SQLite file (`[hub] db`, default `~/.local/share/usage-poller/usage.db`).
Copying it with `cp` while a poll is writing can produce a torn copy. Use SQLite's online backup instead:

```bash
sqlite3 ~/.local/share/usage-poller/usage.db ".backup '/backups/usage-$(date +%F).db'"
```

Without the `sqlite3` CLI (it uses the same backup API):

```bash
python3 -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" \
  ~/.local/share/usage-poller/usage.db /backups/usage-$(date +%F).db
```

In Docker, back up from inside the container to a mounted directory, or stop it and copy the volume:

```bash
docker compose exec usage-poller python -c "import sqlite3; s=sqlite3.connect('/home/app/.local/share/usage-poller/usage.db'); d=sqlite3.connect('/home/app/.local/share/usage-poller/backup.db'); s.backup(d); d.close(); s.close()"
docker compose cp usage-poller:/home/app/.local/share/usage-poller/backup.db ./usage-$(date +%F).db
```

A nightly cron entry with the first command plus `find /backups -name 'usage-*.db' -mtime +30 -delete`
is plenty. To restore, stop the jobs (`usage-poller uninstall poll` / `serve`, or `docker compose stop`),
put the backup in place as `usage.db`, delete any leftover `usage.db-wal` and `usage.db-shm`, and start
them again.

For a portable copy of the data (not a restorable backup), use `usage-poller export`, e.g.
`usage-poller export --what daily --format csv --out usage-daily.csv`.

## Upgrading

```bash
pipx upgrade usage-poller          # or: pip install -U git+https://github.com/<owner>/usage-poller
usage-poller install poll          # re-run so the job points at the current interpreter
```

The database schema migrates itself on first open. In Docker: `git pull && docker compose up -d --build`.
