# Integrations

Ways to see your quota where you already work, without polling Anthropic more than you need to.

| Integration | What it gives you | Network calls to Anthropic |
|---|---|---|
| [Claude Code status line](#claude-code-status-line) | Weekly %, other devices, forecast under every prompt; **also records the account %** | none |
| [MCP server](#mcp-server) | Claude itself can check your quota ("should I wait before this refactor?") | none |
| [Prometheus `/metrics`](#prometheus-metrics) | Grafana dashboards and alerting | none |
| [JSON API](#json-api) | Scripts, widgets, other dashboards | none |
| [cron / launchd](#scheduling-cron-launchd-systemd) | Keep the numbers fresh | whatever the account source does |

All of these read the hub's SQLite database. Run them on the hub (or point `--config` at a
config whose `[hub] db` is the hub's database).

---

## Claude Code status line

Claude Code runs a status line command on every refresh and pipes it a JSON object. Since
Claude Code v2.1.80 that object can include `rate_limits`: the same account-wide 5-hour and
weekly numbers `/usage` shows. `usage-poller statusline` uses that in two ways:

1. **It records them.** If `rate_limits` is present, the windows (`week`, `five_hour`, and any
   `seven_day_<model>` as `week_<model>`) are stored for the configured account, at most once
   per 60 s. That's account data with **zero extra API calls**.
2. **It prints one line** built from the database. It never uses the network:

   ```
   62% wk · other 18% · 100% Sun 04:38 · 5h 12%
   ```

   That's this week's account % · other devices + web (account % minus your known devices) ·
   when you'll hit 100% at the current pace (or `→85% at reset` if you won't) · the 5-hour window.

It finishes quickly: SQLite waits at most 150 ms for a lock, a 300 ms wall-clock guard covers
the rest, and on any error (no config, locked DB, malformed input) it prints what it can from
stdin alone. It always exits 0.

### Setup

Add this to `~/.claude/settings.json` yourself (usage-poller never edits it):

```json
{
  "statusLine": {
    "type": "command",
    "command": "usage-poller statusline"
  }
}
```

If `usage-poller` isn't on Claude Code's `PATH`, use the absolute path (`which usage-poller`),
or `python3 -m usage_poller statusline` with the package installed. Pass `--config PATH`
before `statusline` if your config isn't in a default location.

To check it by hand:

```bash
echo '{"rate_limits":{"seven_day":{"used_percentage":62,"resets_at":"2026-12-23T19:00:00Z"}}}' \
  | usage-poller statusline
```

### Options

```toml
[statusline]
format = "{week}% wk · other {other}% · {forecast} · 5h {five_hour}%"   # default
color = true            # ANSI colors: >= 90 red, >= 75 yellow
account = "default"     # which account to record into / show (default: the first one)
record = true           # store rate_limits from stdin
min_interval_s = 60     # at most one stored reading per this many seconds (all sessions together)
budget_ms = 300         # wall-clock guard
```

The format is split on ` · `. A segment whose placeholders have no value yet is left out, so
the line never shows `?` or empty gaps.

| Placeholder | Example | Meaning |
|---|---|---|
| `{week}` | `62` | Weekly account % (fresh from stdin if present, else the latest stored) |
| `{other}` | `18` | Other devices + web: `week` − known devices' % (from the latest poll) |
| `{local}` | `44` | Known devices' % of the weekly limit (latest poll) |
| `{five_hour}` | `12` | 5-hour window % |
| `{forecast}` | `100% Sun 04:38` / `→85% at reset` | When 100% is reached at the current pace, in `[hub] timezone` |
| `{resets_in}` | `2d 6h` | Time until the weekly reset |
| `{model}` | `Opus` | `model.display_name` from Claude Code |
| `{session_cost}` | `$1.23` | `cost.total_cost_usd` for this session |

Colors apply to a whole segment, based on the week %, 5-hour % or projected % it contains.
A window whose reset time has passed is treated as unknown.

### Use only status-line data (no OAuth polling)

Polling the OAuth usage endpoint from several places gets you HTTP 429s. If you use Claude Code
regularly, let the status line be the account source instead:

```toml
[account]
source = "statusline"
max_age_s = 1800        # optional: readings older than this count as missing
```

`usage-poller poll` then takes the latest stored windows (no network) and still collects
devices, computes "other devices + web", forecasts and alerts as usual. If no Claude Code
session has refreshed its status line within `max_age_s`, the poll records the account % as
unknown, with a warning.

The status line only records on the machine where the hub database lives. On other machines,
it shows nothing unless they can reach that database.

---

## MCP server

`usage-poller mcp` is a small read-only [MCP](https://modelcontextprotocol.io) server over stdio:
newline-delimited JSON-RPC 2.0, protocol version `2025-06-18`, standard library only.

```bash
claude mcp add usage-poller -- usage-poller mcp
# with a specific config:
claude mcp add usage-poller -- usage-poller --config ~/.config/usage-poller/config.toml mcp
```

For other MCP clients, the equivalent JSON config is:

```json
{"mcpServers": {"usage-poller": {"command": "usage-poller", "args": ["mcp"]}}}
```

### Tools

Every tool takes an optional `account` (default: the first configured account). Results are a
JSON string in a text content block (and the same object in `structuredContent`). Errors, such
as an unknown account, a missing database or a bad argument, come back with `isError: true`.

| Tool | Arguments | Returns |
|---|---|---|
| `get_usage_status` | `account?` | `week_pct`, `resets_at`, `hours_to_reset`, `local_pct`/`local_usd`, `other_pct`/`other_usd`, `limit_usd` (+ source), `remaining_usd`, `five_hour_pct`, `forecast`, `anomalies`, `warnings` |
| `get_device_usage` | `account?` | $ this week per device, split by source (`claude_code`, `codex`, `hermes:<profile>`, …), with tokens, last seen and stale flag |
| `get_usage_history` | `account?`, `limit?` (1–104, default 12) | one entry per weekly cycle, newest first |
| `should_i_wait` | `estimated_cost_usd`, `account?` | `verdict` (`go` / `tight` / `wait`), `fits`, `remaining_usd`, `expected_other_usage_usd`, `week_pct_after_job`, `reasoning` |

`should_i_wait` logic: what's left is (100 − week %) of the weekly limit in $.

- **wait**: the job costs more than what's left. Wait for the reset (or split the job).
- **tight**: the job fits now, but the job plus the usage expected at the current pace until the
  reset exceeds what's left.
- **go**: the job fits with room to spare.

A 5-hour window at 80% or more is mentioned in the reasoning. Dollar amounts are API-equivalent
estimates, so treat a borderline result as borderline.

The server opens the database read-only for each call and never makes network requests.

---

## Prometheus `/metrics`

`usage-poller serve` exposes Prometheus text format at `/metrics`:

| Metric | Labels |
|---|---|
| `usage_poller_account_pct` | `account` |
| `usage_poller_local_pct` | `account` |
| `usage_poller_other_pct` | `account` |
| `usage_poller_limit_usd` | `account` |
| `usage_poller_device_week_usd` | `account`, `device` |
| `usage_poller_window_pct` | `account`, `window` |
| `usage_poller_forecast_hours_to_100` | `account` (absent if 100% isn't reached before the reset) |
| `usage_poller_last_poll_timestamp_seconds` | `account` |

```yaml
# prometheus.yml
scrape_configs:
  - job_name: usage-poller
    scrape_interval: 60s
    static_configs:
      - targets: ["127.0.0.1:8787"]
    # if [hub] read_token is set:
    # authorization: { type: Bearer, credentials_file: /etc/prometheus/usage-poller.token }
```

Example alert rules:

```yaml
groups:
  - name: usage-poller
    rules:
      - alert: ClaudeWeeklyUsageHigh
        expr: usage_poller_account_pct >= 90
      - alert: ClaudeWillHitLimitSoon
        expr: usage_poller_forecast_hours_to_100 < 12
      - alert: UsagePollerStale
        expr: time() - usage_poller_last_poll_timestamp_seconds > 1800
```

---

## JSON API

Also served by `usage-poller serve` (read-only; needs `Authorization: Bearer <read_token>` if
`[hub] read_token` is set):

| Endpoint | Query | Returns |
|---|---|---|
| `GET /api/status` | | `{account_id: status}`: latest poll, limit, forecast, calibration, windows, devices, anomalies, alerts |
| `GET /api/runs` | `account`, `since`, `limit` | poll history (downsampled to ≤ 2000 points) |
| `GET /api/daily` | `since`, `until`, `device` | daily usage rows per device and source |
| `GET /api/account` | `window`, `since`, `account` | account window series (`week`, `five_hour`, …) |
| `GET /api/devices` | | known devices |
| `GET /api/weeks` | `account`, `limit` | one summary per weekly cycle |
| `GET /healthz` | | liveness, never needs a token |

```bash
curl -s http://127.0.0.1:8787/api/status | python3 -c \
  'import json,sys; s=json.load(sys.stdin)["default"]["latest"]; print(s["account_pct"], s["other_pct"])'
```

Without a server, `usage-poller status` prints the same status JSON.

---

## Scheduling (cron, launchd, systemd)

`usage-poller install poll` sets up a launchd agent on macOS or a systemd user timer on Linux
(every 5 minutes by default). `install serve` keeps the dashboard running, and `install push`
does the same for pushing devices. Add `--dry-run` to see the files first. Elsewhere, use cron:

```cron
*/5 * * * * /usr/local/bin/usage-poller poll >> ~/.local/state/usage-poller/poll.log 2>&1
```

Notes:

- With `[account] source = "statusline"`, polling costs nothing on the network, so a shorter
  interval is fine. The account % is only as fresh as the latest status line refresh, though.
- With `source = "oauth"`, keep the interval at 5 minutes or more and poll from **one** machine.
  The status line and MCP server never call the endpoint, so they don't add to the rate limit.
- Background jobs don't inherit your shell's `PATH`. Use absolute paths in cron, and make sure
  `node` (for ccusage) can be found.
