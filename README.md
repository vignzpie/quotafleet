# usage-poller

Track your Claude subscription's weekly limit across every machine you use — and see how much
of it went to **other devices and the web**, the part no local tool can see.

Python 3.11+, standard library only. One SQLite file on one machine (the *hub*).

## Why

Anthropic shows one number for the whole account: *"you've used 62% of this week."* Local tools
like [ccusage](https://github.com/ryoppippi/ccusage) show what *this* machine spent, in
API-equivalent dollars. Neither tells you where the rest went.

usage-poller puts both in one place:

```
other devices + web  =  account-wide weekly %  −  known local usage ($) ÷ weekly limit ($)
```

Every few minutes it reads the account % and collects usage from every device it knows about.
Whatever is left over is the claude.ai web/desktop/mobile apps and any machine you haven't added.
Over time it also estimates your real weekly limit in dollars, forecasts when you'll hit it, and
alerts you before you do.

## How it works

```
                        ┌──────────────────────────┐
                        │        Anthropic         │
                        │  account-wide limits (%) │
                        └────────────▲─────────────┘
                                     │ poll (ONE machine only)
  collected devices                  │
 ┌──────────────────┐        ┌───────┴──────────────────────┐        pushing devices
 │ this machine     │ local  │             HUB              │  HTTPS  ┌──────────────────┐
 │ ~/.claude logs   ├───────►│  usage-poller poll  (timer)  │◄────────┤ work laptop      │
 └──────────────────┘ files  │  usage-poller serve (:8787)  │  POST   │ usage-poller push│
 ┌──────────────────┐        │                              │ /api/   └──────────────────┘
 │ home server / Pi │ rsync  │  usage.db (SQLite)           │ ingest  ┌──────────────────┐
 │                  ├───────►│   devices · usage_daily ·    │◄────────┤ cloud VM         │
 └──────────────────┘ or ssh │   account_windows · runs     │ Bearer  │ usage-poller push│
                             └───────┬──────────────────────┘ token   └──────────────────┘
                                     │
                            dashboard · JSON API · /metrics · alerts
```

- **Collected devices**: the hub reads their logs itself — local folders, logs copied with rsync
  over ssh, or ccusage run remotely over ssh.
- **Pushing devices** (agent mode): run `usage-poller push` on a timer and send their daily rows to
  the hub's ingest API. Good for laptops that come and go, or machines the hub can't ssh into.
- **The account** is polled by one machine (normally the hub) through
  Hermes or Claude Code's existing login.

Only aggregated numbers move: per device, per source, per day — cost, tokens, sessions, cost per
model. Never prompts, never transcripts, never credentials.

## Install

Python 3.11+, no dependencies from PyPI. `node` is needed wherever ccusage runs.

```bash
pipx install git+https://github.com/<owner>/usage-poller     # or: pip install git+https://...
usage-poller --version
```

From a checkout: `pip install .` (or `pip install -e .` to hack on it, or skip installing and run
`python -m usage_poller ...`). ccusage is taken from `node_modules/.bin` in a checkout after the
optional `npm ci` (which pins it), else `ccusage` on `PATH`, else `npx -y ccusage@<pinned>`.
Docker: `docker compose up -d --build`, see [docs/deploy.md](docs/deploy.md#3-docker).

## Quick start

```bash
usage-poller init           # detects ~/.claude, ~/.hermes, ~/.codex; writes ~/.config/usage-poller/config.toml
usage-poller poll           # one snapshot: account %, local %, other devices + web
usage-poller serve          # dashboard on http://127.0.0.1:8787
usage-poller install poll   # every 5 minutes, in the background (launchd / systemd --user)
usage-poller install serve  # keep the dashboard running
```

Other commands: `report` (human summary + forecast), `status` (JSON), `calibrate` (estimate your
limit in $), `devices`, `uninstall <job>`, `backfill [--days N] [--device ID]` (collect past days
of usage; the first poll on an empty database does this for 90 days by itself), and `headroom`
(prints the account with the most capacity left; exits 1 when every account is at 95% or more, so
scripts can switch accounts). Add `--dry-run` to `install`/`uninstall` to see the
exact files and commands first.

## Configuration

One TOML file. `usage-poller init` writes a working one; [`config.example.toml`](config.example.toml)
shows every option, and **[docs/config.md](docs/config.md)** is the full reference.

```toml
[hub]
timezone = "Europe/Berlin"
limit_usd = "auto"            # or your weekly limit in API-equivalent $

[account]
source = "hermes"             # hermes | oauth | none

[[devices]]
id = "laptop"
  [[devices.sources]]
  type = "claude_code"
  dir = "~/.claude"
```

## Multi-device setups

**rsync (collected).** The hub copies a machine's Claude Code logs over ssh, then reads them
locally. Only needs ssh access and rsync on both ends.

```toml
[[devices]]
id = "pi"
  [[devices.sources]]
  type = "claude_code"
  dir = "~/claude-logs/pi"
  sync = { host = "user@raspberrypi.local", key = "~/.ssh/id_ed25519" }
```

**ssh (collected).** Run ccusage *on* the remote machine and read its JSON back; nothing is copied.
Needs node there.

```toml
  [[devices.sources]]
  type = "claude_code"
  ssh_ccusage = { host = "me@build-server" }
```

**push (agent mode).** For machines the hub can't reach. On the hub:

```bash
usage-poller init --hub       # generates [hub] ingest_token
# set listen = "0.0.0.0:8787" (or put it behind a reverse proxy / VPN)
# add  [[devices]] id = "work-laptop", remote = true
```

On the device:

```bash
usage-poller init --agent https://hub.example.net:8787
# paste the hub's token into [agent] token
usage-poller push             # test
usage-poller install push     # every 5 minutes
```

If the hub is down, pushes are spooled locally and sent next time. Each push re-sends the last
35 days; rows are upserted, so nothing is double-counted.

## Deploy

**[docs/deploy.md](docs/deploy.md)** covers each setup step by step:

- **Single machine**: `usage-poller install poll` and `install serve` (launchd on macOS, systemd
  `--user` on Linux).
- **Hub on a Raspberry Pi or home server**, with laptops pushing over HTTPS.
- **Docker**: `compose.yaml` runs the hub (dashboard + poll loop) with node and a pinned ccusage
  built in. `~/.claude` and the config are mounted read-only and the DB lives on a volume.
  The `oauth` and `hermes` account sources need credentials on the host, so in a container use
  `[account] source = "statusline"` (fed by a pushing device) or `"none"`.
- **Reverse proxy + TLS**, and **backups** with SQLite's online `.backup`.

To get data out, `usage-poller export --what daily|runs|weeks|account --format csv|json|jsonl
[--since 30d] [--out FILE]`. `--format artifact` writes `{"rows": [...], "meta": [...]}`, the
latest poll per day, for embedding in other dashboards.

## Dashboard

`usage-poller serve` serves a single-page dashboard and a read-only JSON API from the same port:
current account % vs. local %, "other devices + web", per-device breakdown, the week's history,
forecast, and the estimated limit. Also `/api/status`, `/api/runs`, `/api/daily`, `/api/devices`,
`/api/weeks`, Prometheus `/metrics`, and `/healthz`. Set `[hub] read_token` to require a token.

## Integrations

- **Claude Code status line**: `usage-poller statusline` shows `62% wk · other 18% · 100% Sun 04:38 · 5h 12%`
  under every prompt. It also records the account % that Claude Code passes in, with no API calls
  (`[account] source = "statusline"` then needs no OAuth polling at all).
- **MCP server**: `claude mcp add usage-poller -- usage-poller mcp` lets Claude check your quota
  itself, e.g. `should_i_wait` before a big job.
- **Prometheus `/metrics`**, the **JSON API**, and cron/launchd scheduling.

Setup and options: **[docs/integrations.md](docs/integrations.md)**.

## Alerts

Each `poll` checks thresholds (default 50/75/90/100% — each fires once per week; crossing several
at once sends one message naming the highest), the forecast ("you'll hit 100% in ~9 h"), anomalies,
and after each weekly reset sends a summary ("Last week: 87% (known 62%, other 25%)"). Notify via
`stdout`, `macos`, `ntfy:<topic>`, or `webhook:<url>` (Slack/Discord-compatible):

```toml
[alerts]
thresholds = [75, 90, 100]
notify = ["macos", "ntfy:my-claude-usage"]
forecast_warn_hours = 12
quiet_hours = "23:00-08:00"   # hold alerts overnight, send one summary after; >= 100% still goes out
min_interval_minutes = 60     # cooldown per kind for forecast and anomaly alerts
```

## Privacy and security

- **Tokens never leave the device they're on.** Account polling uses Hermes or reads Claude
  Code's login read-only; the token is used only for the request to Anthropic, never stored in
  the database, never refreshed by usage-poller, and never pushed.
- **The ingest token** is the only secret that crosses machines. It authorizes writes for pushing
  devices — treat it like a password, send it over HTTPS or a private network, and rotate it by
  changing it in the hub's config and on each device. The hub only accepts rows for the device id
  in the payload, and never for a device the hub collects itself. `init` writes config files with mode `0600`.
- **Binds to localhost by default** (`127.0.0.1:8787`). Expose it deliberately, ideally behind a
  VPN or reverse proxy with TLS, and set `read_token` if anyone else can reach it.
- **Poll the account from one machine only.** Several pollers multiply requests and can trip
  rate limits.
- **The OAuth usage endpoint is undocumented and rate-limited.** It can change or break without
  notice. usage-poller caches responses and backs off; keep the poll interval at 5 minutes or more.

See [SECURITY.md](SECURITY.md) for the threat model, what is stored, how each token is handled,
and how to report a vulnerability.

## Limitations

- Account % comes in whole points, so resolution is ~1% of your limit (≈ $20 on a $1,950 limit).
- Dollar figures are API-equivalent estimates from ccusage/Hermes, not what Anthropic meters
  internally; the limit estimate (`calibrate`) needs a few days of data to settle.
- Hermes sessions are counted on the day they *start*.
- "Other devices + web" also absorbs anything misattributed — pricing gaps, logs that haven't
  synced yet, a device that's offline.
- Usage near the weekly reset can land in either week.
- Background jobs: macOS (launchd) and Linux (systemd --user). Elsewhere, use cron.

## Migrating from v0.1

v0.1 wrote `data/snapshots.jsonl`. Import it into the new database once:

```bash
usage-poller init
usage-poller import-legacy data/snapshots.jsonl
```

Then install the new job (`usage-poller install poll`) and stop the old one you set up by hand.
The new jobs use the `io.github.usage-poller.*` label, so they never collide with an existing job.

## Development

```bash
python -m unittest discover -s tests
```

CI runs the suite on Linux and macOS with Python 3.11–3.13. Standard library only — please keep
it that way.

## License

TBD.
