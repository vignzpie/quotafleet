"""Backfill, the poll collection window, schema migration and the backfill/headroom CLI."""
import datetime as dt
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from unittest import mock

from usage_poller import cli, config, db, poller, sources
from usage_poller.models import AccountWindow, PollRun, UsageDay
from usage_poller.sources.base import Source


def utc_today():
    return dt.datetime.now(dt.timezone.utc).date()


class FakeSource(Source):
    """Records the since_date of every collect(); returns $1 per day from since_date to today."""
    type = "fake"
    calls: list[tuple[str, str]] = []

    def collect(self, since_date):
        FakeSource.calls.append((self.device.id, since_date))
        d, today = dt.date.fromisoformat(since_date), utc_today()
        rows = []
        while d <= today:
            rows.append(UsageDay(self.device.id, "fake", d.isoformat(), 1.0))
            d += dt.timedelta(days=1)
        return rows, []


def make_cfg(db_path=":memory:", devices=None, **hub):
    devices = devices if devices is not None else [
        {"id": "laptop", "name": "Laptop", "sources": [{"type": "fake"}]},
        {"id": "pi", "name": "Pi", "sources": [{"type": "fake"}]},
        {"id": "work-laptop", "remote": True, "sources": [{"type": "fake"}]}]
    return config.load(data={"hub": {"db": db_path, "timezone": "UTC", "limit_usd": 1000, **hub},
                             "account": {"source": "none"}, "devices": devices, "alerts": {"notify": []}})


class FakeSourceMixin:
    def setUp(self):
        FakeSource.calls = []
        p = mock.patch.dict(sources.SOURCES, {"fake": FakeSource})
        p.start()
        self.addCleanup(p.stop)
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)


class BackfillTest(FakeSourceMixin, unittest.TestCase):
    def test_backfill_all_collected_devices(self):
        cfg = make_cfg()
        now = dt.datetime.now(dt.timezone.utc)
        r = poller.backfill(cfg, self.conn, days=10, now=now)
        since = (utc_today() - dt.timedelta(days=10)).isoformat()
        self.assertEqual(r["since"], since)
        self.assertEqual(r["devices"], ["laptop", "pi"])           # remote device is not collected
        self.assertEqual(sorted(FakeSource.calls), [("laptop", since), ("pi", since)])
        self.assertEqual(r["new_rows"], 22)
        self.assertEqual(db.get_setting(self.conn, "backfilled_since"), since)
        # again with fewer days: idempotent, keeps the earliest date
        r2 = poller.backfill(cfg, self.conn, days=3, now=now)
        self.assertEqual(r2["new_rows"], 0)
        self.assertEqual(db.get_setting(self.conn, "backfilled_since"), since)

    def test_backfill_one_device(self):
        r = poller.backfill(make_cfg(), self.conn, days=2, device_ids=["pi"])
        self.assertEqual([c[0] for c in FakeSource.calls], ["pi"])
        self.assertEqual(r["devices"], ["pi"])
        self.assertIsNone(db.get_setting(self.conn, "backfilled_since"))   # partial: not recorded
        with self.assertRaises(ValueError):
            poller.backfill(make_cfg(), self.conn, device_ids=["nope"])

    def test_first_poll_backfills_once(self):
        cfg = make_cfg()
        poller.poll(cfg, self.conn)
        since90 = (utc_today() - dt.timedelta(days=poller.BACKFILL_DAYS)).isoformat()
        self.assertEqual(sorted(FakeSource.calls), [("laptop", since90), ("pi", since90)])   # no second collect
        self.assertEqual(db.get_setting(self.conn, "backfilled_since"), since90)
        FakeSource.calls = []
        poller.poll(cfg, self.conn)
        self.assertTrue(all(s > since90 for _, s in FakeSource.calls))

    def test_no_auto_backfill_when_usage_exists(self):
        db.upsert_usage(self.conn, [UsageDay("laptop", "fake", utc_today().isoformat(), 1.0)])
        poller.poll(make_cfg(), self.conn)
        self.assertIsNone(db.get_setting(self.conn, "backfilled_since"))
        since90 = (utc_today() - dt.timedelta(days=poller.BACKFILL_DAYS)).isoformat()
        self.assertTrue(all(s > since90 for _, s in FakeSource.calls))

    def test_poll_recollects_previous_days(self):
        cfg = make_cfg()
        db.set_setting(self.conn, "backfilled_since", "2026-01-01")
        now = dt.datetime.now(dt.timezone.utc)
        # week started an hour ago: collect still reaches back RECOLLECT_DAYS
        reset = (now + dt.timedelta(days=7) - dt.timedelta(hours=1)).isoformat()
        cfg.accounts[0].source = "x"
        with mock.patch("usage_poller.account.fetch", return_value=[AccountWindow("t", "week", 1.0, reset)]):
            r = poller.poll(cfg, self.conn)[0]
        two_ago = (now.date() - dt.timedelta(days=poller.RECOLLECT_DAYS)).isoformat()
        self.assertEqual({s for _, s in FakeSource.calls}, {two_ago})
        # but the week's local $ only counts days since the week start
        week_days = (now.date() - (now - dt.timedelta(hours=1)).date()).days + 1   # 2 just after midnight
        self.assertEqual(r.local_usd, 2.0 * week_days)
        # a week that started 5 days ago is collected from its start
        start = now - dt.timedelta(days=5)
        self.assertEqual(poller.collect_since(cfg, start, now), start.date().isoformat())


class MigrationTest(unittest.TestCase):
    def test_v1_to_v2_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            with closing(sqlite3.connect(path)) as old:
                old.executescript(db.SCHEMA)
                old.execute("PRAGMA user_version=1")
                old.execute("INSERT INTO alerts (ts, kind, key, message) VALUES ('t','threshold','k','(covered by 90%)')")
                old.execute("INSERT INTO alerts (ts, kind, key, message) VALUES ('t','threshold','k2','real')")
                old.commit()
            for _ in range(2):
                with closing(db.connect(path)) as conn:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                    idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                    self.assertIn("usage_daily_date", idx)
                    self.assertEqual([r[0] for r in conn.execute("SELECT message FROM alerts")], ["real"])
                    self.assertEqual(db.migrate(conn), db.SCHEMA_VERSION)

    def test_new_db_gets_indexes(self):
        with closing(db.connect(":memory:")) as conn:
            plan = " ".join(r[-1] for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT date, sum(cost_usd) FROM usage_daily WHERE date >= '2026-01-01' GROUP BY date"))
            self.assertIn("usage_daily_date", plan)


class CliTest(FakeSourceMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "usage.db")
        self.cfg_path = os.path.join(self.tmp.name, "config.toml")
        self.write_cfg()

    def write_cfg(self, accounts=('default',)):
        acc = "".join(f'[[accounts]]\nid = "{a}"\nsource = "none"\n' for a in accounts)
        with open(self.cfg_path, "w") as f:
            f.write(f'[hub]\ndb = "{self.db}"\ntimezone = "UTC"\nlimit_usd = 1000\n{acc}'
                    '[alerts]\nnotify = []\n'
                    '[[devices]]\nid = "laptop"\n[[devices.sources]]\ntype = "fake"\n')

    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(["--config", self.cfg_path, *args])
        return code, out.getvalue()

    def test_backfill_command(self):
        code, out = self.run_cli("backfill", "--days", "5")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["new_rows"], 6)
        code, _ = self.run_cli("backfill", "--device", "nope")
        self.assertEqual(code, 2)

    def test_poll_status_report_close_everything(self):
        # run under -W error::ResourceWarning to prove connections and the lock file are closed
        for cmd in (["poll"], ["status"], ["report"], ["devices"], ["calibrate"], ["headroom"]):
            self.assertIn(self.run_cli(*cmd)[0], (0, 1))

    def seed(self, account, pct, resets):
        now = dt.datetime.now(dt.timezone.utc)
        with closing(db.connect(self.db)) as conn:
            db.insert_poll_run(conn, PollRun(ts=now.isoformat(timespec="seconds"), account=account, week_start=None,
                                             resets_at=resets.isoformat(), account_pct=pct, local_usd=0,
                                             limit_usd=1000, local_pct=0, other_pct=pct))

    def test_headroom_command(self):
        self.write_cfg(("personal", "work"))
        code, out = self.run_cli("headroom")
        self.assertEqual((code, out.strip()), (0, "no account usage known yet; run: usage-poller poll"))
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
        self.seed("personal", 96.0, later)
        self.seed("work", 40.0, later)
        code, out = self.run_cli("headroom")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("work\t40% used"))
        self.seed("work", 97.0, later)
        code, out = self.run_cli("headroom", "--json")
        self.assertEqual(code, 1)
        self.assertEqual([r["account"] for r in json.loads(out)], ["personal", "work"])


if __name__ == "__main__":
    unittest.main()
