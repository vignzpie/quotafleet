# Configuration reference

One TOML file describes the hub, the account, and every device. `usage-poller init` writes a
starter one; [`config.example.toml`](../config.example.toml) shows everything with comments.

**Where it's read from** (first match wins):

1. `--config PATH`
2. `$USAGE_POLLER_CONFIG`
3. `./config.toml`
4. `~/.config/usage-poller/config.toml`

Paths accept `~` and `$VARS`. The same file format is used on the hub and on pushing devices;
a pushing device just has an `[agent]` table and usually only its own `[[devices]]` entry.

---

## `[hub]`

| Key | Default | Meaning |
|---|---|---|
| `db` | `~/.local/share/usage-poller/usage.db` | The SQLite database. Lives on the hub only. |
| `timezone` | `"UTC"` | IANA zone (e.g. `"Europe/Berlin"`). Daily usage is grouped by local date in this zone, on every device. |
| `limit_usd` | `1950` | Your weekly limit in API-equivalent dollars, or `"auto"` to use the calibrated estimate (see `usage-poller calibrate`). |
| `default_limit_usd` | `1950` (or `limit_usd` if numeric) | Used while `limit_usd = "auto"` has no estimate yet. |
| `listen` | `"127.0.0.1:8787"` | Address for `usage-poller serve`. Use `0.0.0.0:8787` (or a reverse proxy) only if other machines must reach it. |
| `ingest_token` | unset | Enables `POST /api/ingest` for pushing devices. Without it the endpoint returns 404. Env fallback: `USAGE_POLLER_TOKEN`. |
| `week_reset` | unset | When no reset time is known yet (no account polled), past weeks in the history are cut at this local weekday and time, e.g. `"thu 00:30"`. Unset: ISO weeks (Monday 00:00). Once Anthropic's `resets_at` is known it is used instead. |
| `read_token` | unset | If set, every dashboard/API request except `/healthz` needs it (`Authorization: Bearer …`, or `?token=…` once, which sets a cookie). |
| `max_devices` | `50` | At most this many devices may be created by pushes. Devices declared in `[[devices]]` with `remote = true` don't count. Further new device ids get HTTP 403. |
| `accept_account_windows` | `false` | `true`: store `account_windows` that pushing devices send (`[agent] account = true`), for accounts configured here. Otherwise they're ignored, so a device can't fake the account %. |
| `cookie_secure` | `false` | `true`: mark the dashboard cookie `Secure` even without `X-Forwarded-Proto: https` (set it when an HTTPS proxy fronts the hub). |
| `device_tokens` | unset | Optional table `{ "<device id>" = "<token>" }`. A device token may push only as that device. Enables the ingest API even without `ingest_token`. |

Pushes may only use device ids that are not collected by the hub itself: a `[[devices]]` entry
without `remote = true` (or a device the hub has collected) can't be written by a push. See
[SECURITY.md](../SECURITY.md).

## `[account]` (or `[[accounts]]`)

The subscription whose limits `/usage` shows. **Poll it from one machine only** — usually the hub.
Use `[[accounts]]` (array) to track more than one subscription.

| Key | Default | Meaning |
|---|---|---|
| `id` | `"default"` | Name stored with every reading. |
| `source` | `"hermes"` | `hermes`, `oauth`, or `none`. |

**`source = "hermes"`** runs `hermes usage --json`; Hermes owns the token and its refresh.

| Key | Default |
|---|---|
| `hermes_bin` | `~/.local/bin/hermes` |

**`source = "oauth"`** reads Claude Code's existing login *read-only* (macOS Keychain item
`Claude Code-credentials`, else `~/.claude/.credentials.json`) and calls the usage endpoint
directly. It never refreshes the token — refresh tokens rotate, and refreshing would log Claude
Code out. If it has expired, open Claude Code once.

| Key | Default | Meaning |
|---|---|---|
| `credentials_file` | `~/.claude/.credentials.json` | Where to read the token on Linux (or if the Keychain has none). |
| `keychain_service` | `"Claude Code-credentials"` | macOS Keychain item name. |
| `min_interval_s` | `120` | Serve the cached response if it's younger than this. The endpoint is rate-limited. |
| `timeout_s` | `20` | HTTP timeout. |
| `cache_file` | `<db>.account-cache.json` | Last good response (never the token). |

**`source = "none"`** skips the account; the dashboard shows local usage only.

## `[[devices]]`

One entry per machine.

| Key | Default | Meaning |
|---|---|---|
| `id` | required | Short id, letters/digits/`-_.`, ≤ 64 chars. Stored with every row. |
| `name` | `id` | Display name. |
| `remote` | `false` | `true`: this device pushes its own numbers (agent mode); the hub doesn't collect it. |
| `sources` | `[]` | `[[devices.sources]]` tables, below. |

### Source `claude_code`

Claude Code usage via [ccusage](https://github.com/ryoppippi/ccusage), from the JSONL logs under
`<dir>/projects`. Needs `node` (ccusage is run from `node_modules`, a global install, or a pinned `npx`).

| Key | Default | Meaning |
|---|---|---|
| `dir` | `"~/.claude"` | Folder containing `projects/`. A list reads several. |
| `timeout_s` | `120` | Limit for the local ccusage run. |
| `sync` | unset | `{ host, key, remote_dir = ".claude/projects/", timeout_s = 300 }` — rsync a remote machine's logs into `dir` first (over ssh, `BatchMode`), then read them here. If the copy fails, the last copy is used and a warning is recorded. |
| `ssh_ccusage` | unset | `{ host, key, port, dir, remote_cmd, login_shell = true, timeout_s = 180 }` — run ccusage *on* the remote machine over ssh instead of copying logs. Needs `node`/`npx` there, or `remote_cmd` (e.g. `"node ~/ccusage/dist/index.js"`). |

### Source `hermes`

Hermes agent sessions, read from each profile's `state.db` (opened read-only).

| Key | Default | Meaning |
|---|---|---|
| `home` | `"~/.hermes"` | Reads `<home>/state.db` (profile `default`) and `<home>/profiles/*/state.db`. Each profile is stored as source `hermes:<profile>`. |

### Source `ccusage_agent`

Any other coding agent ccusage understands (Codex, OpenCode, Gemini, Amp, Copilot, …).

| Key | Default | Meaning |
|---|---|---|
| `agent` | required | The ccusage sub-command, e.g. `"codex"`. |
| `name` | `agent` | Source name stored in the DB. |
| `env` | `{}` | Extra environment, e.g. `{ CODEX_HOME = "~/.codex" }` (`~` expanded). |
| `timeout_s` | `120` | |
| `ssh_ccusage` | unset | As for `claude_code` (plus `env`). |

## `[alerts]`

| Key | Default | Meaning |
|---|---|---|
| `thresholds` | `[50, 75, 90, 100]` | Account-% levels; each alerts once per weekly reset. |
| `notify` | `["stdout"]` | Any of: `stdout`, `macos` (Notification Center), `ntfy:<topic>` (ntfy.sh), `ntfy:<https url>` (self-hosted), `webhook:<url>` (POSTs JSON with `text` and `content`, so Slack and Discord both work). |
| `forecast_warn_hours` | `24` | Alert when the forecast says you'll reach 100% within this many hours. |
| `quiet_hours` | unset | Local-time range like `"23:00-08:00"` (may wrap midnight). Alerts are logged but held, then sent as one summary on the first poll after it ends. Thresholds of 100% or more are sent anyway. |
| `min_interval_minutes` | `60` | Cooldown per alert kind (forecast, early reset, drain spike, stale device): another alert of the same kind within this many minutes waits for a later poll. `0` disables it. |

Besides these, the first poll after a weekly reset sends a summary of the week that ended
(`Last week: 87% (known 62%, other 25%)`), once.

## `[analytics]` (optional tuning)

| Key | Default | Meaning |
|---|---|---|
| `forecast_hours` | `6` | Pace is measured over this many recent hours. |
| `calibrate_min_rise` | `3` | Account-% rise needed for one calibration stretch. |
| `calibrate_weeks` | `8` | Only weeks that reset within this many weeks count. |
| `stale_device_hours` | `2` | A collected device unseen for longer is flagged. |
| `drain_spike_points` | `10` | Account-% rise within an hour that counts as a spike. |
| `early_reset_points` | `20` | Account-% drop before `resets_at` that counts as an early reset. |
| `anomaly_lookback_hours` | `24` | Anomalies newer than this are reported/alerted. |

## `[agent]` (pushing devices only)

| Key | Default | Meaning |
|---|---|---|
| `hub_url` | required | e.g. `"http://hub.local:8787"`. `/api/ingest` is appended. Use https or a private network (LAN, VPN): the token is sent with every push. |
| `device` | required | The `[[devices]]` id in this file to collect and push. |
| `days` | `35` | How many days to re-send each time. Rows are upserted on the hub, so overlap is harmless and late-arriving logs get picked up. |
| `account` | `false` | `true`: also fetch `[account]` here and send its windows (for when this device, not the hub, is the one polling the account). The hub stores them only with `[hub] accept_account_windows = true`. |
| `token` | `[hub].ingest_token`, then `$USAGE_POLLER_TOKEN` | The hub's ingest token. |

If the hub can't be reached, the payload is kept in `~/.local/state/usage-poller/spool/`
(`$XDG_STATE_HOME` respected, at most 200 files) and sent, oldest first, on the next push.

## Environment variables

| Variable | Meaning |
|---|---|
| `USAGE_POLLER_CONFIG` | Config path (after `--config`). |
| `USAGE_POLLER_TOKEN` | Ingest token, if not in the file. Background jobs don't inherit your shell, so prefer the file (it's written `0600`) for jobs. |
| `XDG_STATE_HOME` | Base for the push spool (default `~/.local/state`). |

## Files

| Path | What |
|---|---|
| `~/.config/usage-poller/config.toml` | Default config. |
| `~/.local/share/usage-poller/usage.db` | Hub database (`[hub] db`). |
| `~/.local/state/usage-poller/<job>.log` | Logs of installed background jobs. |
| `~/.local/state/usage-poller/spool/` | Unsent pushes. |
| `~/Library/LaunchAgents/io.github.usage-poller.<job>.plist` | macOS jobs (`usage-poller install`). |
| `~/.config/systemd/user/usage-poller-<job>.{service,timer}` | Linux jobs. |
