import unittest

from usage_poller import config, db, poller
from usage_poller.models import AccountWindow, UsageDay


def cfg(**hub):
    return config.load(data={"hub": {"db": ":memory:", "timezone": "UTC", "limit_usd": 1000, **hub},
                             "account": {"source": "none"},
                             "devices": [{"id": "a", "sources": []}]})


class CoreTest(unittest.TestCase):
    def test_upsert_is_idempotent(self):
        conn = db.connect(":memory:"); self.addCleanup(conn.close)
        row = UsageDay("a", "claude_code", "2026-12-18", 10.0, 5)
        db.upsert_usage(conn, [row]); row.cost_usd = 12.5; db.upsert_usage(conn, [row])
        self.assertEqual(db.usage_by_device_since(conn, "2026-12-01"), {"a": 12.5})

    def test_poll_without_account(self):
        c = cfg(); conn = db.connect(":memory:"); self.addCleanup(conn.close)
        runs = poller.poll(c, conn)
        self.assertEqual(len(runs), 1)
        self.assertIsNone(runs[0].account_pct)
        self.assertEqual(db.latest_poll_run(conn)["local_usd"], 0)

    def test_other_pct(self):
        c = cfg(); conn = db.connect(":memory:"); self.addCleanup(conn.close)
        import datetime as dt
        today = dt.date.today().isoformat()
        db.upsert_usage(conn, [UsageDay("a", "claude_code", today, 250.0)])
        from unittest import mock
        reset = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3)).isoformat()
        with mock.patch("usage_poller.account.fetch", return_value=[AccountWindow("t", "week", 40.0, reset)]):
            c.accounts[0].source = "x"
            r = poller.poll(c, conn, collect=False)[0]
        self.assertEqual(r.local_pct, 25.0)
        self.assertEqual(r.other_pct, 15.0)


if __name__ == "__main__":
    unittest.main()
