"""Benchmark-style guard: status() on a year of 5-minute polls stays fast.

The target is < 200 ms on a laptop; the assertion is a loose 1.5 s so slow CI machines don't flake.
"""
import datetime as dt
import json
import time
import unittest

from usage_poller import analytics, db

try:
    from tests.helpers import make_cfg
except ImportError:  # discovered with tests/ as top level
    from helpers import make_cfg

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
FIRST_RESET = dt.datetime(2025, 12, 18, 19, 0, tzinfo=UTC)
YEAR_OF_POLLS = 365 * 24 * 12        # 105,120


def seed_year(conn, now=NOW, n=YEAR_OF_POLLS):
    """n poll_runs (and as many account_windows readings, like a statusline-fed hub) every 5 min up to
    now, each week climbing to ~80%, plus two devices' daily usage."""
    start = now - dt.timedelta(minutes=5 * (n - 1))
    runs, wins = [], []
    reset = FIRST_RESET
    for i in range(n):
        t = start + dt.timedelta(minutes=5 * i)
        while reset <= t:
            reset += dt.timedelta(days=7)
        frac = 1 - (reset - t).total_seconds() / (7 * 86400)
        pct, local = float(int(80 * frac)), round(600 * frac, 2)
        ts, r = t.isoformat(timespec="seconds"), reset.isoformat()
        runs.append((ts, "default", (reset - dt.timedelta(days=7)).isoformat(), r, pct, local, 1000.0,
                     round(local / 10, 1), round(pct - local / 10, 1), json.dumps({"laptop": local}), "[]"))
        wins.append((ts, "default", "week", pct, r))
        if i % 12 == 0:
            wins.append((ts, "default", "five_hour", 10.0, None))
    conn.executemany("""INSERT INTO poll_runs (ts, account, week_start, resets_at, account_pct, local_usd, limit_usd,
                        local_pct, other_pct, by_device, errors) VALUES (?,?,?,?,?,?,?,?,?,?,?)""", runs)
    conn.executemany("INSERT INTO account_windows (ts, account, window, used_pct, resets_at) VALUES (?,?,?,?,?)", wins)
    d, usage = start.date(), []
    while d <= now.date():
        usage += [(dev, "claude_code", d.isoformat(), 40.0) for dev in ("laptop", "pi")]
        d += dt.timedelta(days=1)
    conn.executemany("INSERT INTO usage_daily (device, source, date, cost_usd) VALUES (?,?,?,?)", usage)
    conn.commit()


class StatusPerformanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = db.connect(":memory:")
        seed_year(cls.conn)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_status_on_a_year_of_polls(self):
        cfg = make_cfg()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM poll_runs").fetchone()[0], YEAR_OF_POLLS)
        analytics.status(self.conn, cfg, now=NOW)            # warm up (sqlite page cache, parse cache)
        t = time.perf_counter()
        st = analytics.status(self.conn, cfg, now=NOW)
        took = time.perf_counter() - t
        self.assertLess(took, 1.5, f"status() took {took * 1000:.0f} ms")
        # and it still computed real answers
        self.assertEqual(st["forecast"]["method"], "window")
        self.assertEqual(st["calibration"]["confidence"], "high")
        self.assertEqual(st["snapshot"]["account_pct_source"], "window")
        self.assertAlmostEqual(sum(d["week_usd"] for d in st["devices"]), st["snapshot"]["local_usd"])

    def test_report_on_a_year_of_polls(self):
        t = time.perf_counter()
        analytics.report_text(self.conn, make_cfg(), now=NOW)
        self.assertLess(time.perf_counter() - t, 1.5)


if __name__ == "__main__":
    unittest.main()
