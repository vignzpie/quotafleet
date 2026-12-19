import datetime as dt
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from usage_poller import account, config, db, statusline
from usage_poller.config import AccountCfg
from usage_poller.models import UsageDay

try:
    from tests.helpers import add_run
except ImportError:  # run from inside tests/
    from helpers import add_run

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
RESET = dt.datetime(2026, 12, 22, 19, 0, tzinfo=UTC)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SAMPLE = {
    "session_id": "test-session", "model": {"id": "claude-opus-5-5", "display_name": "Opus"},
    "workspace": {"current_dir": "/tmp/project"}, "cost": {"total_cost_usd": 1.234},
    "rate_limits": {
        "five_hour": {"used_percentage": 12, "resets_at": "2026-12-19T15:00:00Z"},
        "seven_day": {"used_percentage": 62.4, "resets_at": RESET.isoformat()},
    },
}


class Stdin(io.StringIO):
    def isatty(self):
        return False


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="up-sl-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.db = os.path.join(self.dir, "t.db")
        self.cfg = self.make_cfg()

    def make_cfg(self, **sl):
        data = {"hub": {"db": self.db, "timezone": "UTC", "limit_usd": 1000}, "account": {"source": "statusline"},
                "alerts": {"notify": []}, "statusline": {"color": False, **sl}}
        return config.load(data=data)

    def run_sl(self, payload, cfg=None, now=NOW):
        out = io.StringIO()
        text = payload if isinstance(payload, str) else json.dumps(payload)
        rc = statusline.run(stdin=Stdin(text), stdout=out, cfg=cfg or self.cfg, now=now)
        self.assertEqual(rc, 0)
        return out.getvalue()

    def windows(self):
        conn = db.connect(self.db)
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM account_windows ORDER BY id")]
        finally:
            conn.close()


class ParseTest(unittest.TestCase):
    def test_current_field_names(self):
        w = statusline.parse_rate_limits(SAMPLE)
        self.assertEqual(w["week"]["used_pct"], 62.4)
        self.assertEqual(w["week"]["resets_at"], "2026-12-22T19:00:00+00:00")
        self.assertEqual(w["five_hour"], {"used_pct": 12.0, "resets_at": "2026-12-19T15:00:00+00:00",
                                          "key": "five_hour"})

    def test_lenient_variants(self):
        w = statusline.parse_rate_limits({"rate_limits": {
            "seven_day": {"utilization": "40%", "resets_at": 1798311600},          # epoch seconds
            "5h": {"remaining_percentage": 70, "reset_at": 1798311600000},        # epoch ms, remaining
            "seven_day_opus": {"used_percent": 5},
            "mystery": {"used_percentage": 1}, "seven_day_sonnet": None, "garbage": "x"}})
        self.assertEqual(w["week"]["used_pct"], 40.0)
        self.assertEqual(w["week"]["resets_at"], w["five_hour"]["resets_at"])
        self.assertEqual(w["five_hour"]["used_pct"], 30.0)
        self.assertEqual(w["week_opus"]["used_pct"], 5.0)
        self.assertEqual(set(w), {"week", "five_hour", "week_opus"})

    def test_list_shape_and_junk(self):
        w = statusline.parse_rate_limits({"rate_limits": [{"window": "seven_day", "utilization": 9},
                                                          {"type": "five_hour", "used_percentage": True}, 3]})
        self.assertEqual(list(w), ["week"])
        for junk in ({}, {"rate_limits": None}, {"rate_limits": "x"}, {"rate_limits": {"seven_day": {}}}):
            self.assertEqual(statusline.parse_rate_limits(junk), {})

    def test_read_payload_malformed(self):
        self.assertEqual(statusline.read_payload(Stdin("{not json")), {})
        self.assertEqual(statusline.read_payload(Stdin("[1,2]")), {})
        self.assertEqual(statusline.read_payload(Stdin("")), {})

    def test_render_drops_empty_segments_and_colors(self):
        v = {"week": "93", "other": None, "five_hour": "80", "forecast": None,
             "_severity": {"week": 93.0, "five_hour": 80.0}}
        self.assertEqual(statusline.render(v, color=False), "93% wk · 5h 80%")
        colored = statusline.render(v, color=True)
        self.assertIn("\033[31m93% wk\033[0m", colored)
        self.assertIn("\033[33m5h 80%\033[0m", colored)
        self.assertEqual(statusline.render({"week": "10", "_severity": {"week": 10.0}}, "{week}% · {nope}"), "10%")

    def test_fmt_duration(self):
        self.assertEqual(statusline.fmt_duration(3 * 86400 + 7 * 3600 + 5), "3d 7h")
        self.assertEqual(statusline.fmt_duration(3600 + 5 * 60), "1h 05m")
        self.assertEqual(statusline.fmt_duration(-5), "0m")


class RecordTest(Base):
    def test_records_windows(self):
        out = self.run_sl(SAMPLE)
        ws = {w["window"]: w for w in self.windows()}
        self.assertEqual(set(ws), {"week", "five_hour"})
        self.assertEqual(ws["week"]["used_pct"], 62.4)
        self.assertEqual(ws["week"]["account"], "default")
        self.assertEqual(ws["week"]["resets_at"], RESET.isoformat())
        self.assertEqual(json.loads(ws["week"]["raw"]), {"source": "statusline", "key": "seven_day"})
        self.assertEqual(out, "62% wk · 5h 12%\n")

    def test_rate_limited(self):
        conn = db.connect(self.db)
        w = statusline.parse_rate_limits(SAMPLE)
        self.assertTrue(statusline.record(conn, "default", w, now=1000.0))
        self.assertFalse(statusline.record(conn, "default", w, now=1030.0))
        self.assertTrue(statusline.record(conn, "default", w, now=1061.0))
        self.assertFalse(statusline.record(conn, "default", {}, now=5000.0))
        self.assertTrue(statusline.record(conn, "other", w, now=1062.0))     # per account
        self.assertEqual(conn.execute("SELECT count(*) FROM account_windows").fetchone()[0], 6)
        conn.close()

    def test_two_calls_insert_once(self):
        self.run_sl(SAMPLE)
        self.run_sl(SAMPLE)
        self.assertEqual(len(self.windows()), 2)

    def test_configured_account_and_no_record(self):
        self.run_sl(SAMPLE, cfg=self.make_cfg(account="work"))
        self.assertEqual({w["account"] for w in self.windows()}, {"work"})
        self.run_sl(SAMPLE, cfg=self.make_cfg(record=False, min_interval_s=0))
        self.assertEqual(len(self.windows()), 2)

    def test_without_rate_limits(self):
        out = self.run_sl({"model": {"display_name": "Opus"}, "cost": {"total_cost_usd": 0.5}})
        self.assertEqual(self.windows(), [])
        self.assertEqual(out, "\n")       # nothing known yet; default format has no model/cost

    def test_malformed_input_still_prints_from_db(self):
        self.run_sl(SAMPLE)
        self.assertEqual(self.run_sl("{oops"), "62% wk · 5h 12%\n")
        self.assertEqual(self.run_sl({"rate_limits": "garbage"}), "62% wk · 5h 12%\n")
        self.assertEqual(len(self.windows()), 2)

    def test_expired_window_not_shown(self):
        self.run_sl(SAMPLE)
        later = dt.datetime(2026, 12, 19, 16, 0, tzinfo=UTC)    # after the 5h reset
        self.assertEqual(self.run_sl("", now=later), "62% wk\n")

    def test_bad_db_path_falls_back_to_stdin(self):
        cfg = config.load(data={"hub": {"db": os.path.join(self.dir, "nodir", "x", "t.db")},
                                "statusline": {"color": False}})
        self.assertEqual(self.run_sl(SAMPLE, cfg=cfg), "62% wk · 5h 12%\n")


class OutputTest(Base):
    def seed(self):
        conn = db.connect(self.db)
        start = NOW - dt.timedelta(hours=4)
        for i, p in enumerate([50, 52, 54, 56, 58]):
            add_run(conn, start + dt.timedelta(hours=i), p, local=200.0 + 10 * i, resets=RESET,
                    by_device={"laptop": 200.0 + 10 * i})
        # live local totals come from usage_daily: $240 this week (laptop $200 + pi $40)
        db.upsert_usage(conn, [UsageDay("laptop", "claude_code", "2026-12-16", 120.0),
                               UsageDay("laptop", "claude_code", "2026-12-19", 80.0),
                               UsageDay("pi", "claude_code", "2026-12-18", 40.0),
                               UsageDay("laptop", "claude_code", "2026-12-14", 999.0)])   # last week
        conn.close()

    def test_full_line_from_db(self):
        self.seed()
        out = self.run_sl(SAMPLE)
        # week 62 (fresh, from stdin) - local 24% (latest run: $240 of $1000) = other 38
        self.assertEqual(out, "62% wk · other 38% · 100% Sun 09:00 · 5h 12%\n")

    def test_all_placeholders(self):
        self.seed()
        cfg = self.make_cfg(format="{week}|{other}|{local}|{five_hour}|{forecast}|{resets_in}|{model}|{session_cost}")
        self.assertEqual(self.run_sl(SAMPLE, cfg=cfg), "62|38|24|12|100% Sun 09:00|3d 7h|Opus|$1.23\n")

    def test_db_only_uses_snapshot(self):
        self.seed()
        out = self.run_sl({"model": {"display_name": "Opus"}})
        # no stored windows: the week % comes from the latest poll (58%), local live from usage_daily
        self.assertEqual(out, "58% wk · other 34% · 100% Sun 09:00\n")

    def test_colors(self):
        self.seed()
        out = self.run_sl({"rate_limits": {"seven_day": {"used_percentage": 91, "resets_at": RESET.isoformat()}}},
                          cfg=self.make_cfg(color=True))
        self.assertTrue(out.startswith("\033[31m91% wk\033[0m"))
        self.assertIn("\033[31m100% Sun 09:00\033[0m", out)

    def test_other_not_mixed_across_weeks(self):
        self.seed()
        out = self.run_sl({"rate_limits": {"seven_day": {"used_percentage": 3,
                                                         "resets_at": (RESET + dt.timedelta(days=7)).isoformat()}}})
        self.assertNotIn("other", out)

    def test_recent_forecast_matches_full(self):
        from usage_poller import analytics
        self.seed()
        conn = db.connect(self.db)
        self.assertEqual(statusline.recent_forecast(conn, self.cfg, "default"),
                         analytics.forecast(conn, self.cfg, "default"))
        conn.close()


class SubprocessTest(Base):
    def test_cli_end_to_end(self):
        path = os.path.join(self.dir, "c.toml")
        with open(path, "w") as f:
            f.write(f'[hub]\ndb = "{self.db}"\nlimit_usd = 1000\n[account]\nsource = "statusline"\n'
                    '[statusline]\ncolor = false\n')
        env = {**os.environ, "PYTHONPATH": ROOT}
        t = time.monotonic()
        p = subprocess.run([sys.executable, "-m", "usage_poller", "--config", path, "statusline"],
                           input=json.dumps(SAMPLE), capture_output=True, text=True, env=env, timeout=30)
        self.assertLess(time.monotonic() - t, 5)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("62% wk", p.stdout)
        p = subprocess.run([sys.executable, "-m", "usage_poller", "--config", os.path.join(self.dir, "missing.toml"),
                            "statusline"], input="{bad", capture_output=True, text=True, env=env, timeout=30,
                           cwd=self.dir)
        self.assertEqual((p.returncode, p.stdout), (0, "\n"))


class AccountSourceTest(Base):
    def test_fetch_latest_windows(self):
        now = time.time()
        ts = dt.datetime.fromtimestamp(now - 30, UTC).isoformat(timespec="seconds")
        old = dt.datetime.fromtimestamp(now - 7200, UTC).isoformat(timespec="seconds")
        conn = db.connect(self.db)
        conn.execute("INSERT INTO account_windows (ts, account, window, used_pct, resets_at) VALUES (?,?,?,?,?)",
                     (old, "default", "week", 10.0, RESET.isoformat()))
        conn.execute("INSERT INTO account_windows (ts, account, window, used_pct, resets_at) VALUES (?,?,?,?,?)",
                     (old, "default", "week_opus", 1.0, None))
        conn.commit()
        statusline.record(conn, "default", statusline.parse_rate_limits(SAMPLE), now=now - 30)
        conn.close()
        wins = account.fetch(AccountCfg(source="statusline"), self.cfg)
        by = {w.window: w for w in wins}
        self.assertEqual(set(by), {"week", "five_hour"})      # the 2 h old opus window is dropped
        self.assertEqual(by["week"].used_pct, 62.4)
        self.assertEqual(by["week"].ts, ts)
        self.assertEqual(by["week"].raw["source"], "statusline")

    def test_stale_or_missing(self):
        with self.assertRaisesRegex(RuntimeError, "no statusline data"):
            account.fetch(AccountCfg(source="statusline"), self.cfg)
        conn = db.connect(self.db)
        conn.close()
        with self.assertRaisesRegex(RuntimeError, "no statusline data"):
            account.fetch(AccountCfg(source="statusline"), self.cfg)
        conn = db.connect(self.db)
        statusline.record(conn, "default", statusline.parse_rate_limits(SAMPLE), now=time.time() - 4000)
        conn.close()
        with self.assertRaisesRegex(RuntimeError, "min old"):
            account.fetch(AccountCfg(source="statusline"), self.cfg)
        self.assertEqual(len(account.fetch(AccountCfg(source="statusline", options={"max_age_s": 5000}), self.cfg)), 2)

    def test_poll_uses_statusline_data(self):
        from usage_poller import poller
        conn = db.connect(self.db)
        statusline.record(conn, "default", statusline.parse_rate_limits(SAMPLE))
        runs = poller.poll(self.cfg, conn, collect=False)
        conn.close()
        self.assertEqual(runs[0].account_pct, 62.4)
        self.assertEqual(runs[0].resets_at, RESET.isoformat())
        self.assertEqual(runs[0].errors, [])

    def test_repeated_polls_do_not_copy_windows(self):
        from usage_poller import poller
        conn = db.connect(self.db)
        self.addCleanup(conn.close)
        statusline.record(conn, "default", statusline.parse_rate_limits(SAMPLE))
        for _ in range(3):
            self.assertEqual(poller.poll(self.cfg, conn, collect=False)[0].account_pct, 62.4)
        self.assertEqual(conn.execute("SELECT count(*) FROM account_windows").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT count(*) FROM poll_runs").fetchone()[0], 3)


class SnapshotPlaceholderTest(Base):
    seed = OutputTest.seed

    def test_other_never_negative(self):
        self.seed()
        out = self.run_sl({"rate_limits": {"seven_day": {"used_percentage": 20, "resets_at": RESET.isoformat()}}},
                          cfg=self.make_cfg(format="{week}|{local}|{other}"))
        self.assertEqual(out, "20|24|0\n")      # 20 - 24 would be -4: clamped

    def test_device_placeholder(self):
        self.seed()
        out = self.run_sl(SAMPLE, cfg=self.make_cfg(format="{week}% · me {device}", device="pi"))
        self.assertEqual(out, "62% · me $40.00\n")
        # [agent] device is used when [statusline] device is not set
        cfg = self.make_cfg(format="me {device}")
        cfg.this_device = "laptop"
        self.assertEqual(self.run_sl(SAMPLE, cfg=cfg), "me $200.00\n")
        # a hostname match against [[devices]]
        cfg = self.make_cfg(format="me {device}")
        from usage_poller.config import DeviceCfg
        cfg.devices = [DeviceCfg(id="pi", name="Pi", sources=[])]
        with mock.patch("socket.gethostname", return_value="PI.local"):
            self.assertEqual(self.run_sl(SAMPLE, cfg=cfg), "me $40.00\n")
        with mock.patch("socket.gethostname", return_value="elsewhere"):
            self.assertEqual(self.run_sl(SAMPLE, cfg=cfg), "\n")       # unknown device: segment left out

    def test_headroom_placeholder(self):
        self.seed()
        out = self.run_sl(SAMPLE, cfg=self.make_cfg(format="{week}% · {headroom} left"))
        self.assertEqual(out, "62% · 21h 00m left\n")     # 100% at Sun 09:00, now Sat 12:00
        conn = db.connect(self.db)
        add_run(conn, NOW, 58.0, local=240.0)               # flat now: won't reach 100% before the reset
        for i in range(1, 8):
            add_run(conn, NOW + dt.timedelta(hours=i), 58.0, local=240.0)
        conn.close()
        out = self.run_sl(SAMPLE, cfg=self.make_cfg(format="{week}% · {headroom} left"),
                          now=NOW + dt.timedelta(hours=7))
        self.assertEqual(out, "62%\n")


if __name__ == "__main__":
    unittest.main()
