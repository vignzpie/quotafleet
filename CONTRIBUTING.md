# Contributing

Thanks for helping. Bug reports, new sources and doc fixes are all welcome.

## Ground rules

- **Standard library only** in `usage_poller/`, on Python 3.11+. No runtime dependencies, so it
  installs anywhere with a plain `pip install`. Dev-only tools are fine if nothing imports them.
- **Never move sensitive data.** Sources return aggregated numbers per device, source and day
  (cost, tokens, sessions, cost per model). No prompts, no transcripts, no credentials, no
  file paths from the user's machine in the database or in pushes.
- **No personal details** in code, tests, fixtures or docs: use placeholders such as `<owner>`,
  `laptop`, `pi`, `hub.example.net` and `America/New_York`.
- Keep changes focused, and add a line under `## [Unreleased]` in `CHANGELOG.md` for anything
  user-visible.

## Setup

```bash
git clone https://github.com/<owner>/usage-poller && cd usage-poller
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
npm ci            # optional: a pinned local ccusage, only needed to run the real sources
```

## Running the tests

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests       # what CI runs (plus -v)
python3 -m unittest tests.test_export                                 # one module
python3 -m unittest tests.test_export.ExportTest.test_daily_csv       # one test
```

The suite needs no network, no node and no real Claude login: subprocesses, HTTP calls and the
clock are mocked, and databases are `:memory:` or in a temp dir. Tests must close every SQLite
connection and file they open (`self.addCleanup(conn.close)`); `-W error::ResourceWarning` turns
leaks into failures.

CI (`.github/workflows/ci.yml`) runs the suite on Linux and macOS with Python 3.11–3.13, and
builds the wheel and smoke-tests it in a clean virtualenv. To check packaging locally:

```bash
python3 -m pip wheel --no-deps -w /tmp/up-dist .
python3 -m venv /tmp/up-venv && /tmp/up-venv/bin/pip install /tmp/up-dist/usage_poller-*.whl
/tmp/up-venv/bin/usage-poller --help
```

Try the dashboard without real data: `python -m usage_poller.server --demo` (see `server.py`), or
point a throwaway config at a temp DB.

## Adding a source

A *source* reads one kind of local usage log on one device and returns one row per local day.

1. Create `usage_poller/sources/<name>.py` with a subclass of `Source` (`sources/base.py`):

   ```python
   from ..models import UsageDay
   from .base import Source, run


   class MyToolSource(Source):
       """My Tool usage from its local logs.

       Options ([[devices.sources]] table):
         type = "mytool"
         dir  = "~/.mytool"     where its logs live
       """
       type = "mytool"

       def collect(self, since_date: str) -> tuple[list[UsageDay], list[str]]:
           rows, warnings = [], []
           # Read logs from self.opts.get("dir"), bucket by local date in self.cfg.tz,
           # keep dates >= since_date (YYYY-MM-DD).
           rows.append(UsageDay(device=self.device.id, source=self.type, date="2026-12-19",
                                cost_usd=1.23, tokens=4567, models={"model-name": 1.23}, sessions=2))
           return rows, warnings
   ```

   - `self.device` is the `DeviceCfg`, `self.opts` the source's TOML table without `type`, and
     `self.cfg` the whole `Config` (`cfg.tz`, `cfg.timezone`).
   - Return problems you can recover from as warning strings rather than raising. Raise only when
     nothing could be collected; the poller records the error and carries on with other sources.
   - Open other programs' databases read-only (`sqlite3.connect("file:...?mode=ro", uri=True)`) and
     shell out with `base.run()` and a timeout.
   - If the tool is supported by ccusage, you may not need a new source at all: try
     `type = "ccusage_agent"` with `agent = "<name>"` first.

2. Register it in `SOURCES` in `usage_poller/sources/__init__.py`.
3. If `usage-poller init` can detect the tool, add that to `usage_poller/setup.py`.
4. Document the options in `docs/config.md` (and `config.example.toml` if it's common).
5. Add tests in `tests/test_sources.py`: put a small, anonymised sample of the tool's output in
   `tests/fixtures/`, and mock subprocesses and file paths so the test runs anywhere.

## Commits and pull requests

- One logical change per commit, with a message that says why.
- Run the full test suite before opening a PR; CI must be green.
- For security issues, don't open a public issue; see `SECURITY.md`.
