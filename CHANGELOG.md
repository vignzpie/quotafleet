# Changelog

All notable changes to this project are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) (pre-1.0: minor versions may
change the config or CLI).

## [Unreleased]

## [0.3.0] - 2026-12-19

### Added
- `usage-poller statusline`: a Claude Code status line that also records the account-wide %
  Claude Code passes in, and the `statusline` account source that reuses those readings with no
  extra API calls.
- `usage-poller mcp`: a read-only MCP server over stdio so Claude can check the remaining quota.
- `usage-poller backfill`: collect past days of usage for hub-collected devices; an empty
  database backfills automatically on the first poll.
- `usage-poller headroom`: the account with the most capacity left, with an exit code for scripts.
- `usage-poller export`: daily usage, polls, weekly summaries or account windows as CSV, JSON or
  JSON Lines, plus an `artifact` format (latest poll per day) for external dashboards.
- Docker image and `compose.yaml` for running a hub, with a pinned ccusage built in.
- `docs/deploy.md` (single machine, home-server hub, Docker, reverse proxy, backups),
  `CONTRIBUTING.md`, this changelog.
- CI builds the wheel and smoke-tests it in a clean virtualenv.
- `--version` also prints the Python and SQLite versions.

### Changed
- Dashboard: weekly history built from daily data, per-source and multi-account views,
  clipped forecast, local-only past weeks.
- Package metadata for `pip install .` / `pipx install git+...`; only the web assets ship as data.
- `package.json` is now only an optional, pinned ccusage install for checkouts.
- The v0.1 `legacy_poll.py` moved to `contrib/` (unsupported; `import-legacy` still reads its data).
- Example configs and docs use generic names, hosts and timezones.

### Security
- Hardening of the HTTP server, ingest API, agent and account sources (token handling, input
  limits, safer defaults). See `SECURITY.md`.

## [0.2.0] - 2026-12-19

### Added
- Installable `usage_poller` package with a `usage-poller` CLI (Python standard library only).
- One TOML config for the hub and every device; `usage-poller init` writes a starter config.
- Central SQLite database (devices, daily usage, account windows, poll runs, alerts) with
  schema migrations.
- Multi-device collection: local logs, rsync over ssh, ccusage over ssh, and agent mode
  (`usage-poller push`) with an authenticated ingest API, spooling and idempotent upserts.
- Sources: Claude Code (via ccusage), Hermes, and other agents ccusage understands.
- Account sources: Hermes, Claude Code's OAuth login (read-only, cached, backed off), or none.
- Web dashboard and read-only JSON API, Prometheus `/metrics`, `/healthz`, optional read token.
- Analytics: forecast, weekly limit calibration in dollars, anomaly detection, weekly summaries.
- Alerts on thresholds, forecast and anomalies via stdout, macOS notifications, ntfy or webhooks,
  with quiet hours and cooldowns.
- `usage-poller install|uninstall` for launchd (macOS) and systemd user units (Linux).
- `usage-poller import-legacy` for v0.1 data.

## [0.1.0] - 2026-12-19

### Added
- A single script that polled the account-wide weekly %, summed local usage from ccusage and
  Hermes, and appended "other devices + web" snapshots to a JSON Lines file, with a text report
  and a JSON export for a dashboard.

[Unreleased]: https://github.com/<owner>/usage-poller/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/<owner>/usage-poller/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/<owner>/usage-poller/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/<owner>/usage-poller/releases/tag/v0.1.0
