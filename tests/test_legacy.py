import json
import os
import tempfile
import unittest

from usage_poller import analytics, db, legacy

try:
    from tests.helpers import make_cfg
except ImportError:
    from helpers import make_cfg

SNAP = {"ts": "2026-12-19T17:14:49+00:00", "errors": [], "account_pct": 92.0, "resets_at": "2026-12-23T19:00:00+00:00",
        "fable_pct": 0.0, "surfaces": "Claude Code 99%", "week_start": "2026-12-16T19:00:00+00:00",
        "local": {"mac_claude_code": 20.0, "pi_claude_code": 10.0, "hermes_default": 0, "hermes_research": 880.0,
                  "hermes_scraper": 0}, "local_usd": 910.0, "limit_usd": 1950.0, "local_pct": 46.7,
        "other_pct": 45.3, "other_usd": 883.35}


class LegacyTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        fd, self.path = tempfile.mkstemp(suffix=".jsonl")
        os.close(fd)
        self.addCleanup(os.remove, self.path)

    def write(self, rows):
        with open(self.path, "a") as f:
            for r in rows:
                f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")

    def test_device_mapping(self):
        self.assertEqual(legacy.device_for("mac_claude_code"), "mac")
        self.assertEqual(legacy.device_for("pi_claude_code"), "pi")
        self.assertEqual(legacy.device_for("hermes_research"), "mac")
        self.assertEqual(legacy.device_for("codex"), "codex")
        self.assertEqual(legacy.by_device(SNAP["local"]), {"mac": 900.0, "pi": 10.0})

    def test_import_and_idempotent(self):
        later = dict(SNAP, ts="2026-12-19T17:35:25+00:00", account_pct=93.0, local_usd=910.35)
        failed = {"ts": "2026-12-19T17:40:00+00:00", "errors": ["account: timeout"]}
        no_account = dict(SNAP, ts="2026-12-19T17:45:00+00:00", errors=["account: x"])
        del no_account["account_pct"], no_account["other_pct"], no_account["fable_pct"]
        self.write([SNAP, later, "", "not json", failed, no_account])
        c = legacy.import_jsonl(self.conn, self.path)
        self.assertEqual(c, {"lines": 5, "imported": 3, "skipped_existing": 0, "skipped_incomplete": 1, "invalid": 1,
                             "account_windows": 4})
        runs = db.poll_runs(self.conn)
        self.assertEqual([r["ts"] for r in runs], [SNAP["ts"], later["ts"], no_account["ts"]])
        r0 = runs[0]
        self.assertEqual(r0["by_device"], {"mac": 900.0, "pi": 10.0})
        self.assertEqual((r0["account_pct"], r0["local_usd"], r0["limit_usd"], r0["local_pct"], r0["other_pct"]),
                         (92.0, 910.0, 1950.0, 46.7, 45.3))
        self.assertEqual(r0["resets_at"], SNAP["resets_at"])
        self.assertEqual(r0["week_start"], SNAP["week_start"])
        self.assertIsNone(runs[2]["account_pct"])
        self.assertEqual(runs[2]["errors"], ["account: x"])
        self.assertEqual(len(db.account_series(self.conn, "week")), 2)
        self.assertEqual(len(db.account_series(self.conn, "week_fable")), 2)
        # again: nothing new
        c2 = legacy.import_jsonl(self.conn, self.path)
        self.assertEqual((c2["imported"], c2["skipped_existing"]), (0, 3))
        self.assertEqual(len(db.poll_runs(self.conn)), 3)
        self.assertEqual(len(db.account_series(self.conn, "week")), 2)
        # appended line is picked up
        self.write([dict(SNAP, ts="2026-12-19T18:00:00+00:00")])
        self.assertEqual(legacy.import_jsonl(self.conn, self.path)["imported"], 1)

    def test_imported_history_feeds_analytics(self):
        rows = [dict(SNAP, ts=f"2026-12-19T{10 + i:02d}:00:00+00:00", account_pct=60.0 + 4 * i,
                     local_usd=500 + 60 * i, local={"mac_claude_code": 500 + 60 * i}, local_pct=None, other_pct=None)
                for i in range(8)]
        self.write(rows)
        legacy.import_jsonl(self.conn, self.path)
        cfg = make_cfg(limit="auto")
        cal = analytics.calibrate(self.conn, cfg, now=analytics.parse("2026-12-19T18:00:00+00:00"))
        self.assertEqual(cal["n"], 7)
        self.assertAlmostEqual(cal["estimate_usd"], 1500.0)
        ws = analytics.weeks(self.conn, cfg)
        self.assertEqual(ws[0]["polls"], 8)
        self.assertEqual(ws[0]["by_device"], {"mac": 920.0})
        self.assertEqual(db.poll_runs(self.conn)[0]["other_pct"], round(60 - 100 * 500 / 1950, 1))

    def test_real_snapshots_file_if_present(self):
        p = os.environ.get("USAGE_POLLER_LEGACY_JSONL",
                           os.path.join(os.path.dirname(__file__), "..", "data", "snapshots.jsonl"))
        if not os.path.exists(p):
            self.skipTest("no v0.1 data (set USAGE_POLLER_LEGACY_JSONL)")
        c = legacy.import_jsonl(self.conn, p)   # in-memory DB only
        self.assertEqual(c["invalid"], 0)
        self.assertEqual(c["imported"] + c["skipped_incomplete"], c["lines"])
        self.assertIn("Account (all devices + web)", analytics.report_text(self.conn, make_cfg()))


if __name__ == "__main__":
    unittest.main()
