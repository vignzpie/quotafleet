import contextlib
import csv
import datetime as dt
import io
import json
import os
import tempfile
import unittest

from usage_poller import cli, config, db, export
from usage_poller.models import AccountWindow, UsageDay

try:
    from tests.helpers import RESET, add_run
except ImportError:  # run from inside tests/ (unittest discover -s tests)
    from helpers import RESET, add_run

UTC = dt.timezone.utc


def make_cfg(tz="America/New_York", path=":memory:", accounts=None):
    return config.load(data={"hub": {"db": path, "timezone": tz, "limit_usd": 1000},
                             "accounts": accounts or [{"id": "default", "source": "none"}],
                             "devices": [{"id": "laptop", "sources": []}], "alerts": {"notify": []}})


def seed(conn):
    db.upsert_usage(conn, [UsageDay("laptop", "claude_code", "2026-12-10", 12.5, 100, {"opus": 12.5}, 2),
                           UsageDay("pi", "claude_code", "2026-12-12", 3.0, 30),
                           UsageDay("laptop", "hermes", "2026-12-14", 1.25, 7)])
    # America/New_York is UTC-5 in December.
    add_run(conn, dt.datetime(2026, 12, 13, 14, 0, tzinfo=UTC), 10.0, local=50.0)    # local 12-13
    add_run(conn, dt.datetime(2026, 12, 13, 22, 0, tzinfo=UTC), 12.0, local=60.0)    # local 12-13 (latest)
    add_run(conn, dt.datetime(2026, 12, 14, 3, 0, tzinfo=UTC), 14.0, local=70.0)     # still local 12-13!
    add_run(conn, dt.datetime(2026, 12, 14, 20, 0, tzinfo=UTC), 20.0, local=80.0)    # local 12-14
    add_run(conn, dt.datetime(2026, 12, 14, 23, 0, tzinfo=UTC), None, local=81.0)    # local 12-14, no account %
    add_run(conn, dt.datetime(2026, 12, 15, 18, 0, tzinfo=UTC), None, local=90.0)    # local 12-15, only local
    db.insert_account_windows(conn, [AccountWindow("2026-12-13T14:00:00+00:00", "week", 10.0, RESET.isoformat()),
                                     AccountWindow("2026-12-14T20:00:00+00:00", "week", 20.0, RESET.isoformat()),
                                     AccountWindow("2026-12-14T20:00:00+00:00", "five_hour", 4.0, None)])


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        seed(self.conn)

    def test_artifact_latest_poll_per_local_day(self):
        out = json.loads(export.export(self.conn, self.cfg, fmt="artifact"))
        self.assertEqual(set(out), {"rows", "meta"})
        rows = out["rows"]
        self.assertEqual([r["date"] for r in rows], ["2026-12-13", "2026-12-14", "2026-12-15"])
        self.assertEqual(list(rows[0]), list(export.ARTIFACT_FIELDS))
        self.assertEqual(rows[0]["account_pct"], 14.0)          # 03:00 UTC on the 14th is the 13th in New York
        self.assertEqual(rows[0]["at"], "2026-12-14T03:00:00+00:00")
        self.assertEqual(rows[1]["account_pct"], 20.0)          # later poll without an account % doesn't win
        self.assertIsNone(rows[2]["account_pct"])               # a local-only day is still listed
        self.assertEqual(rows[2]["local_usd"], 90.0)
        self.assertEqual(rows[1]["limit_usd"], 1000.0)
        meta = {m["label"]: m["value"] for m in out["meta"]}
        self.assertEqual(meta["timezone"], "America/New_York")
        self.assertEqual(meta["account"], "default")
        self.assertIn("how", meta)

    def test_artifact_since_and_what_conflict(self):
        out = json.loads(export.export(self.conn, self.cfg, fmt="artifact", since="2026-12-14"))
        self.assertEqual([r["date"] for r in out["rows"]], ["2026-12-14", "2026-12-15"])
        with self.assertRaises(ValueError):
            export.export(self.conn, self.cfg, what="runs", fmt="artifact")

    def test_daily_csv(self):
        text = export.export(self.conn, self.cfg, what="daily", fmt="csv")
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual([r["date"] for r in rows], ["2026-12-10", "2026-12-12", "2026-12-14"])
        self.assertEqual(rows[0]["device"], "laptop")
        self.assertEqual(json.loads(rows[0]["models"]), {"opus": 12.5})
        self.assertEqual(float(rows[0]["cost_usd"]), 12.5)

    def test_daily_since_relative(self):
        rows = json.loads(export.export(self.conn, self.cfg, what="daily", fmt="json", since="2026-12-12"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(export.parse_since("7d", self.cfg, today=dt.date(2026, 12, 19)), dt.date(2026, 12, 12))
        with self.assertRaises(ValueError):
            export.parse_since("last week", self.cfg)

    def test_runs_jsonl(self):
        text = export.export(self.conn, self.cfg, what="runs", fmt="jsonl", since="2026-12-14")
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(len(rows), 3)                          # since is a local date: 12-14 starts 05:00 UTC
        self.assertEqual(rows[0]["ts"], "2026-12-14T20:00:00+00:00")
        self.assertIsInstance(rows[0]["by_device"], dict)

    def test_runs_csv_none_is_empty(self):
        rows = list(csv.DictReader(io.StringIO(export.export(self.conn, self.cfg, what="runs"))))
        self.assertEqual(rows[-1]["account_pct"], "")
        self.assertEqual(json.loads(rows[-1]["by_device"]), {"mac": 90.0})

    def test_weeks_and_account(self):
        weeks = json.loads(export.export(self.conn, self.cfg, what="weeks", fmt="json"))
        self.assertTrue(weeks)
        self.assertTrue(all(w["account"] == "default" for w in weeks))
        polled = [w for w in weeks if not w["local_only"]]
        self.assertEqual(polled[-1]["peak_account_pct"], 20.0)
        acc = json.loads(export.export(self.conn, self.cfg, what="account", fmt="json"))
        self.assertEqual([(r["window"], r["used_pct"]) for r in acc],
                         [("week", 10.0), ("five_hour", 4.0), ("week", 20.0)])
        acc = json.loads(export.export(self.conn, self.cfg, what="account", fmt="json", since="2026-12-14"))
        self.assertEqual(len(acc), 2)

    def test_unknown_account(self):
        with self.assertRaises(ValueError):
            export.export(self.conn, self.cfg, what="runs", account="nope")

    def test_empty_db(self):
        conn = db.connect(":memory:"); self.addCleanup(conn.close)
        self.assertEqual(export.export(conn, self.cfg, what="daily", fmt="csv"), "\n")
        self.assertEqual(json.loads(export.export(conn, self.cfg, fmt="artifact"))["rows"], [])


class ExportCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "usage.db")
        self.config = os.path.join(self.tmp.name, "config.toml")
        with open(self.config, "w") as f:
            f.write(f'[hub]\ndb = {json.dumps(self.db)}\ntimezone = "America/New_York"\nlimit_usd = 1000\n'
                    '[account]\nsource = "none"\n[alerts]\nnotify = []\n')
        conn = db.connect(self.db)
        try:
            seed(conn)
        finally:
            conn.close()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--config", self.config, "export", *args])
        return rc, out.getvalue(), err.getvalue()

    def test_stdout(self):
        rc, out, _ = self.run_cli("--what", "daily", "--format", "jsonl")
        self.assertEqual(rc, 0)
        self.assertEqual(len(out.splitlines()), 3)

    def test_out_file(self):
        dest = os.path.join(self.tmp.name, "sub", "account.json")
        rc, out, _ = self.run_cli("--format", "artifact", "--out", dest)
        self.assertEqual((rc, out), (0, ""))
        with open(dest) as f:
            self.assertEqual(len(json.load(f)["rows"]), 3)
        self.assertEqual([n for n in os.listdir(os.path.dirname(dest)) if n.endswith(".tmp")], [])

    def test_bad_since_exit_2(self):
        rc, _, err = self.run_cli("--since", "yesterday")
        self.assertEqual(rc, 2)
        self.assertIn("--since", err)

    def test_version_details(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["--version"])
        self.assertRegex(out.getvalue(), r"^usage-poller \d+\.\d+\.\d+ \(Python 3\.\d+")


if __name__ == "__main__":
    unittest.main()
