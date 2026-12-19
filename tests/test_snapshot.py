"""One consistent snapshot for status/report (issue: headline vs per-device lines), other % clamping."""
import datetime as dt
import re
import unittest

from usage_poller import analytics, db
from usage_poller.models import AccountWindow, UsageDay

try:
    from tests.helpers import RESET, T0, add_run, make_cfg
except ImportError:  # discovered with tests/ as top level
    from helpers import RESET, T0, add_run, make_cfg

M = dt.timedelta(minutes=1)


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = make_cfg(limit=2000)
        db.upsert_device(self.conn, "laptop", "laptop", "collected", seen_at=(T0 - 5 * M).isoformat())
        db.upsert_device(self.conn, "pi", "pi", "collected", seen_at=(T0 - 5 * M).isoformat())

    def seed_lagging_poll(self):
        # The last poll saw $1,104.60; logs that landed since put the week at $1,250.
        add_run(self.conn, T0 - 40 * M, 92.0, local=1104.60, limit=2000.0, by_device={"laptop": 1000.0, "pi": 104.6})
        db.upsert_usage(self.conn, [UsageDay("laptop", "claude_code", "2026-12-11", 600.0),
                                    UsageDay("laptop", "codex", "2026-12-14", 500.0),
                                    UsageDay("pi", "claude_code", "2026-12-13", 150.0),
                                    UsageDay("laptop", "claude_code", "2026-12-09", 777.0)])   # previous week
        db.insert_account_windows(self.conn, [AccountWindow((T0 - 13 * M).isoformat(), "week", 93.0, RESET.isoformat())])

    def test_report_lines_add_up(self):
        self.seed_lagging_poll()
        txt = analytics.report_text(self.conn, self.cfg, now=T0)
        self.assertIn("Account (all devices + web): 93% as of 13 min ago", txt)
        self.assertIn("Known devices:               62.5%  ($1,250.00 of $2,000)", txt)
        self.assertNotIn("1,104.60", txt)
        devs = [float(m.replace(",", "")) for m in re.findall(r"^    \S+\s+\$([\d,.]+)", txt, re.M)]
        self.assertEqual(sorted(devs), [150.0, 1100.0])
        self.assertAlmostEqual(sum(devs), 1250.0)
        self.assertIn("Other devices + web:         30.5%  (~$610)", txt)     # 93 - 62.5, same numbers

    def test_status_uses_same_snapshot(self):
        self.seed_lagging_poll()
        st = analytics.status(self.conn, self.cfg, now=T0)
        s = st["snapshot"]
        self.assertEqual((s["account_pct"], s["account_pct_source"], s["account_pct_age_minutes"]), (93.0, "window", 13.0))
        self.assertEqual(s["account_pct_age"], "13 min ago")
        self.assertEqual((s["local_usd"], s["local_pct"]), (1250.0, 62.5))
        self.assertEqual(s["by_device"], {"laptop": 1100.0, "pi": 150.0})
        self.assertEqual((s["other_pct"], s["other_pct_raw"], s["other_usd"]), (30.5, 30.5, 610.0))
        self.assertEqual((s["week_start"], s["resets_at"], s["start_date"]),
                         ("2026-12-10T19:00:00+00:00", RESET.isoformat(), "2026-12-10"))
        self.assertAlmostEqual(sum(d["week_usd"] for d in st["devices"]), s["local_usd"])
        self.assertEqual((st["limit_usd"], st["limit_source"]), (s["limit_usd"], s["limit_source"]))
        # device_rows without an explicit snapshot (MCP) agrees too
        rows = analytics.device_rows(self.conn, self.cfg, st["latest"], T0)
        self.assertEqual({d["id"]: d["week_usd"] for d in rows}, {"laptop": 1100.0, "pi": 150.0})
        self.assertEqual(st["latest"]["local_usd"], 1104.6)    # raw poll row is kept as-is

    def test_age_labels(self):
        self.assertEqual([analytics.age_label(x) for x in (None, 0.4, 13, 150, 4000)],
                         ["?", "just now", "13 min ago", "2.5 h ago", "2.8 d ago"])

    def test_reading_from_previous_week(self):
        add_run(self.conn, RESET - 2 * M, 97.0, local=10.0, limit=2000.0)
        s = analytics.snapshot(self.conn, self.cfg, now=RESET + 30 * M)
        self.assertIsNone(s["account_pct"])
        self.assertEqual(s["last_known_pct"], 97.0)
        self.assertEqual(s["resets_at"], (RESET + dt.timedelta(days=7)).isoformat())
        self.assertEqual(s["week_basis"], "inferred")
        self.assertIsNone(s["other_pct"])
        txt = analytics.report_text(self.conn, self.cfg, now=RESET + 30 * M)
        self.assertIn("Account (all devices + web): ? (last known 97%", txt)

    def test_week_without_any_reset_known(self):
        s = analytics.snapshot(self.conn, self.cfg, now=T0)        # Monday: ISO week fallback
        self.assertEqual((s["week_start"], s["week_basis"]), ("2026-12-14T00:00:00+00:00", "configured"))


class OtherClampTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = make_cfg(limit=2000)

    def test_snapshot_and_report_never_negative(self):
        add_run(self.conn, T0, 10.0, local=250.0, limit=2000.0)
        db.upsert_usage(self.conn, [UsageDay("laptop", "claude_code", "2026-12-14", 250.0)])
        s = analytics.snapshot(self.conn, self.cfg, now=T0)
        self.assertEqual((s["local_pct"], s["other_pct"], s["other_pct_raw"], s["other_usd"]), (12.5, 0.0, -2.5, 0.0))
        txt = analytics.report_text(self.conn, self.cfg, now=T0)
        self.assertIn("Other devices + web:         0.0%  (~$0)  [raw -2.5%", txt)

    def test_weeks_and_reset_summary(self):
        old = RESET - dt.timedelta(days=7)
        add_run(self.conn, old - 5 * M, 30.0, local=650.0, limit=2000.0, resets=old)   # other = 30 - 32.5
        add_run(self.conn, old + 5 * M, 0.0, local=0.0, limit=2000.0)
        w = analytics.weeks(self.conn, self.cfg)[1]
        self.assertEqual((w["other_pct"], w["other_pct_raw"]), (0.0, -2.5))
        cur = db.latest_poll_run(self.conn)
        _, msg = analytics._reset_summary(self.conn, cur)
        self.assertIn("other 0%", msg)


class PollerWindowDedupeTest(unittest.TestCase):
    def test_identical_reading_stored_once(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        w = [AccountWindow(T0.isoformat(), "week", 40.0, RESET.isoformat()),
             AccountWindow(T0.isoformat(), "five_hour", 5.0, None)]
        self.assertEqual(db.insert_new_account_windows(conn, w), 2)
        self.assertEqual(db.insert_new_account_windows(conn, w), 0)
        newer = [AccountWindow((T0 + M).isoformat(), "week", 41.0, RESET.isoformat()), w[1]]
        self.assertEqual(db.insert_new_account_windows(conn, newer), 1)
        self.assertEqual(conn.execute("SELECT count(*) FROM account_windows").fetchone()[0], 3)
        self.assertEqual(db.latest_windows(conn)["week"]["used_pct"], 41.0)

    def test_new_indexes_exist(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertTrue({"poll_runs_pct", "poll_runs_resets"} <= names)
        plan = " ".join(r[-1] for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM poll_runs WHERE account=? AND account_pct IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1", ("default",)))
        self.assertIn("poll_runs_pct", plan)


if __name__ == "__main__":
    unittest.main()
