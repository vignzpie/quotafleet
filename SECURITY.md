# Security

## Reporting a vulnerability

Please report security issues **privately** through GitHub's private vulnerability reporting:
open this repository's **Security** tab and choose **Report a vulnerability**. Please don't open a
public issue for anything that could be exploited.

Include what you found, how to reproduce it, and the version (`usage-poller --version`). You
should get an answer within a week. Fixes are released as soon as they're ready and credited in
the changelog unless you'd rather stay anonymous.

Only the latest release gets security fixes.

## Threat model

usage-poller is built for **one person** tracking their own Claude subscription across their own
machines:

- **The hub**: one machine (a laptop, a home server or a Pi) that holds the SQLite database and
  runs `usage-poller serve` (dashboard, JSON API, `/metrics`, optional ingest API).
- **Pushing devices**: machines that run `usage-poller push` and send their daily totals to the
  hub's ingest API over the LAN, a VPN, or HTTPS.
- **Local tools**: the status line command and the MCP server run on the same machine as the
  database and only read it.

What it defends against:

- **Other people on the network** reading your usage or writing fake data. The server binds to
  `127.0.0.1` by default and warns when it listens on all interfaces without `[hub] read_token`.
  Reads need `read_token` when set; writes always need the ingest token (or a device token).
- **A buggy or compromised pushing device** damaging the hub. Every pushed field is validated
  (types, finite non-negative numbers below caps, real dates near today, short printable names).
  A payload holds at most 5000 rows, at most `[hub] max_devices` (50) devices can be created by
  pushes, a push can't write rows for a device the hub collects itself, and account windows from a
  push are ignored unless `[hub] accept_account_windows = true`. With `[hub.device_tokens]`, each
  device gets its own token that can only push as that device.
- **Malicious web pages in your browser** (CSRF, clickjacking, XSS). The ingest API only accepts
  the token in the `Authorization` header, never from a cookie or the URL. The dashboard sends
  `X-Frame-Options: DENY` and a strict Content-Security-Policy (no inline scripts or styles), and
  it renders all data (device, source and model names, alert messages) with `textContent`, never
  as HTML.
- **Token leaks** through logs, files and redirects (see below).

Out of scope:

- **Anyone who holds the shared ingest token** can push as any remote device, within the limits
  above. Use `[hub.device_tokens]` if you want devices isolated from each other.
- **Anyone with a shell on the hub** as your user can read the database and config. Use normal
  account security and disk encryption.
- **Plain HTTP on an untrusted network.** The server doesn't do TLS itself. Use a VPN (e.g.
  Tailscale or WireGuard) or a reverse proxy with TLS if traffic crosses networks you don't
  trust. The agent warns when it would send the token over plain http to another host.
- **Denial of service** by someone who can already reach the port. Requests are size-limited and
  time out, but this isn't built to face the open internet.

## What is stored

The hub's SQLite database (default `~/.local/share/usage-poller/usage.db`) holds:

- per device, source and local date: API-equivalent cost, token counts, session counts and cost
  per model;
- device ids, names, kind (collected or pushed), last-seen time and a small metadata object
  (source types, agent version);
- account limit windows (used %, reset time) and each poll's summary;
- alerts that were sent, and settings such as the calibrated limit.

It holds **no prompts, no conversation content, no file names from your projects and no
credentials**. Pushing devices send only those aggregates. If the hub can't be reached, payloads
are spooled in `~/.local/state/usage-poller/spool/` (directory `0700`, files `0600`).

The `oauth` account source caches the last usage response in `<db>.account-cache.json` (mode
`0600`). It holds the response only, never the token.

## Tokens

| Token | Where it lives | Where it goes |
|---|---|---|
| Claude Code OAuth token (`oauth` account source) | Claude Code's Keychain item or `~/.claude/.credentials.json`, read-only | Only in the `Authorization` header of the request to Anthropic's usage endpoint over verified HTTPS. Never logged, cached, stored in the DB, pushed or refreshed. Redirects are not followed, and error messages never include it. |
| `[hub] ingest_token` / `[agent] token` / `$USAGE_POLLER_TOKEN` | The hub's and each device's config file (`init` writes it `0600`) | Only in the `Authorization: Bearer` header of a push. Compared in constant time. Redirects are not followed (the token would go to the new location); https certificates are verified. |
| `[hub.device_tokens]` | The hub's config, and the matching device's `[agent] token` | Same as the ingest token, but each one only pushes as its own device. |
| `[hub] read_token` | The hub's config | From your browser or Prometheus to the hub. `?token=` is accepted once and answered with an `HttpOnly; SameSite=Strict; Path=/` cookie (`Secure` behind an https proxy that sets `X-Forwarded-Proto`, or with `[hub] cookie_secure = true`). The cookie holds an HMAC derived from the token, not the token itself. The token is removed from the address bar and redacted from request logs, and it's never sent back in a response. |

To rotate a token, change it in the config files and restart `serve` (and update each device).

## Hardening checklist for a LAN hub

1. Keep `listen = "127.0.0.1:8787"` unless other machines must reach it.
2. If you bind to `0.0.0.0`, set `read_token`, and prefer a VPN or an HTTPS reverse proxy.
3. Generate tokens with `usage-poller init --hub` (random, 32 bytes) rather than inventing them.
4. Leave `accept_account_windows` off unless a pushing device really is the one polling the account.
5. Keep `max_devices` close to the number of devices you have.
