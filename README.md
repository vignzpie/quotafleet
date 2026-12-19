# usage-poller

Shows how much of your Claude weekly limit your **other devices + the web** used.

Copy `config.example.json` to `config.json` and edit it. Every 5 minutes it saves one line to `data/snapshots.jsonl`:
- **account %**, from `hermes usage --json` (the same numbers as `/usage`)
- **local $**, from Claude Code on this Mac and the Pi (via ccusage, with the Pi's logs copied over by rsync) plus every Hermes profile
- **other devices + web** = account % − local $ ÷ limit ($1,950, set in `config.json`)

## Use it

```bash
python3 poll.py report
```

To refresh the dashboard, run `python3 poll.py export`, then ask Claude to upload `data/account.json`.

## On and off

It runs from `~/Library/LaunchAgents/local.usage-poller.plist`. To stop it:

```bash
launchctl bootout gui/$(id -u)/local.usage-poller
```

To start it again:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.usage-poller.plist
```

## Limits
- The account % comes in whole points, so 1 point ≈ $19.50.
- The $1,950 limit is a guess. `report` estimates it once there's enough data.
- Hermes costs are counted when a session *starts*.
- The first 30 minutes after the Thursday 00:30 reset count toward the previous week.
