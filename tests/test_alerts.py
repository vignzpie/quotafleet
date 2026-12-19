import io
import json
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import datetime as dt

from usage_poller import alerts, analytics, db

try:
    from tests.helpers import RESET, T0, add_run, make_cfg
except ImportError:
    from helpers import RESET, T0, add_run, make_cfg

H = dt.timedelta(hours=1)


class FakeResp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"ok"


class NotifierTest(unittest.TestCase):
    def test_stdout(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(alerts.send(["stdout"], "hello", pct=50), [])
        self.assertEqual(buf.getvalue(), "ALERT: hello\n")

    def test_macos_passes_text_as_argv(self):
        evil = 'x" & do shell script "rm -rf ~" & "'
        with mock.patch("usage_poller.alerts.subprocess.run") as run:
            self.assertEqual(alerts.send(["macos"], evil), [])
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "osascript")
        self.assertEqual(cmd[3], evil)             # message is a separate argv item
        self.assertNotIn(evil, cmd[2])             # never part of the script
        self.assertIn("item 1 of argv", cmd[2])
        self.assertFalse(run.call_args.kwargs.get("shell"))
        self.assertIn("timeout", run.call_args.kwargs)

    def test_ntfy_topic_and_url(self):
        with mock.patch("usage_poller.alerts.urllib.request.urlopen", return_value=FakeResp()) as op:
            alerts.send(["ntfy:my-topic", "ntfy:https://ntfy.example.com/t", "ntfy:a/b?c"], "hi", pct=95)
        reqs = [c.args[0] for c in op.call_args_list]
        self.assertEqual([r.full_url for r in reqs],
                         ["https://ntfy.sh/my-topic", "https://ntfy.example.com/t", "https://ntfy.sh/a%2Fb%3Fc"])
        self.assertEqual(reqs[0].data, b"hi")
        self.assertEqual(reqs[0].get_method(), "POST")
        self.assertEqual(reqs[0].get_header("Priority"), "high")
        self.assertTrue(all(c.kwargs["timeout"] == alerts.TIMEOUT for c in op.call_args_list))

    def test_webhook_json(self):
        with mock.patch("usage_poller.alerts.urllib.request.urlopen", return_value=FakeResp()) as op:
            alerts.send(["webhook:https://hooks.example.com/x"], "msg", account="acc", pct=77.0)
        req = op.call_args.args[0]
        self.assertEqual(req.full_url, "https://hooks.example.com/x")
        self.assertEqual(json.loads(req.data), {"text": "msg", "content": "msg", "account": "acc", "pct": 77.0})
        self.assertEqual(req.get_header("Content-type"), "application/json")

    def test_failures_become_warnings(self):
        err = io.StringIO()
        with mock.patch("usage_poller.alerts.urllib.request.urlopen", side_effect=urllib.error.URLError("down")), \
                mock.patch("usage_poller.alerts.subprocess.run", side_effect=FileNotFoundError("osascript")), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            w = alerts.send(["ntfy:t", "webhook:https://x.example", "macos", "webhook:file:///etc/passwd",
                             "bogus", "stdout"], "m")
        self.assertEqual(len(w), 5)
        self.assertIn("non-http", w[3])
        self.assertIn("warning:", err.getvalue())


class LogTest(unittest.TestCase):
    def test_record_dedupes_and_recent(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        self.assertTrue(alerts.record(conn, "default", "threshold", "k1", "first", ts="2026-12-01T00:00:00+00:00"))
        self.assertFalse(alerts.record(conn, "default", "threshold", "k1", "again"))
        self.assertTrue(alerts.record(conn, "other", "threshold", "k1", "other acc"))
        self.assertTrue(alerts.already_sent(conn, "default", "k1"))
        self.assertFalse(alerts.already_sent(conn, "default", "k2"))
        for i in range(25):
            alerts.record(conn, "default", "x", f"n{i}", f"m{i}", ts=f"2026-12-02T00:{i:02d}:00+00:00")
        rec = alerts.recent(conn, "default")
        self.assertEqual(len(rec), 20)
        self.assertEqual(rec[0]["message"], "m24")


class DenoiseTest(unittest.TestCase):
    """check_alerts: quiet hours, per-kind cooldown, weekly reset summary, one message per crossing."""

    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        p = mock.patch("usage_poller.alerts.send", return_value=[])
        self.send = p.start()
        self.addCleanup(p.stop)

    def cfg(self, **al):
        return make_cfg(alerts={"thresholds": [50, 75, 90, 100], "notify": ["stdout"], "forecast_warn_hours": 0, **al})

    def sent(self):
        return [c.args[1] for c in self.send.call_args_list]

    def test_parse_quiet_hours(self):
        self.assertEqual(analytics.parse_quiet_hours("23:00-08:00"), (dt.time(23), dt.time(8)))
        self.assertEqual(analytics.parse_quiet_hours("9:30 - 17:00"), (dt.time(9, 30), dt.time(17)))
        self.assertIsNone(analytics.parse_quiet_hours(""))
        with self.assertRaises(ValueError):
            analytics.parse_quiet_hours("23:00")
        cfg = self.cfg(quiet_hours="23:00-08:00")
        at = lambda h, m=0: dt.datetime(2026, 12, 14, h, m, tzinfo=dt.timezone.utc)
        self.assertEqual([analytics.in_quiet_hours(cfg, at(h)) for h in (22, 23, 2, 7, 8, 12)],
                         [False, True, True, True, False, False])
        day = self.cfg(quiet_hours="12:00-13:00")
        self.assertEqual([analytics.in_quiet_hours(day, at(h, 30)) for h in (11, 12, 13)], [False, True, False])

    def test_quiet_hours_hold_then_summarise(self):
        cfg = self.cfg(quiet_hours="23:00-08:00")
        night = dt.datetime(2026, 12, 15, 1, 0, tzinfo=dt.timezone.utc)
        add_run(self.conn, night, 60.0)
        self.assertEqual(analytics.check_alerts(self.conn, cfg, now=night), [])
        add_run(self.conn, night + H, 80.0, local=200.0)          # explained by local use: no drain spike
        self.assertEqual(analytics.check_alerts(self.conn, cfg, now=night + H), [])
        self.send.assert_not_called()
        # held alerts are logged (dedupe, status) but not yet sent
        self.assertEqual(len(analytics.status(self.conn, cfg, now=night + H)["alerts"]), 2)
        add_run(self.conn, night + 2 * H, 100.0, local=400.0)                   # >= 100% bypasses quiet hours
        msgs = analytics.check_alerts(self.conn, cfg, now=night + 2 * H)
        self.assertEqual(msgs, ["[default] Weekly usage at 100% (crossed 100%)"])
        morning = dt.datetime(2026, 12, 15, 8, 5, tzinfo=dt.timezone.utc)
        add_run(self.conn, morning, 100.0, local=400.0)
        msgs = analytics.check_alerts(self.conn, cfg, now=morning)
        self.assertEqual(len(msgs), 1)
        self.assertTrue(msgs[0].startswith("2 alerts held during quiet hours:"))
        self.assertIn("crossed 50%", msgs[0])
        self.assertIn("crossed 75%", msgs[0])
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(analytics.check_alerts(self.conn, cfg, now=morning + H), [])   # summary sent once

    def test_cooldown_per_kind(self):
        cfg = self.cfg(min_interval_minutes=60)
        db.upsert_device(self.conn, "laptop", "Laptop", "collected", seen_at=(T0 - 5 * H).isoformat())
        db.upsert_device(self.conn, "pi", "Pi", "collected", seen_at=(T0 - 5 * H).isoformat())
        add_run(self.conn, T0, 10.0)
        msgs = analytics.check_alerts(self.conn, cfg, now=T0)
        self.assertEqual(len([m for m in msgs if "not collected" in m]), 1)     # second one is in cooldown
        st = analytics.status(self.conn, cfg, now=T0)
        self.assertEqual(len([a for a in st["alerts"] if "not collected" in a["message"]]), 1)
        db.upsert_device(self.conn, "laptop", "Laptop", "collected", seen_at=(T0 + 0.5 * H).isoformat())
        db.upsert_device(self.conn, "laptop", "Laptop", "collected", seen_at=(T0 - 4 * H).isoformat())
        self.assertEqual(analytics.check_alerts(self.conn, cfg, now=T0 + 0.5 * H), [])   # new episode, cooldown
        later = analytics.check_alerts(self.conn, cfg, now=T0 + 1.5 * H)   # deferred one goes out now
        self.assertEqual(len([m for m in later if "not collected" in m]), 1)
        self.assertEqual(analytics.check_alerts(self.conn, cfg, now=T0 + 1.6 * H), [])
        latest = analytics.check_alerts(self.conn, cfg, now=T0 + 2.6 * H)
        self.assertEqual(len([m for m in latest if "not collected" in m]), 1)
        # thresholds are not subject to the cooldown
        add_run(self.conn, T0 + 2.7 * H, 55.0)
        self.assertTrue(any("crossed 50%" in m for m in analytics.check_alerts(self.conn, cfg, now=T0 + 2.7 * H)))

    def test_cooldown_disabled(self):
        cfg = self.cfg(min_interval_minutes=0)
        add_run(self.conn, T0, 10.0)
        for d in ("laptop", "pi"):
            db.upsert_device(self.conn, d, d, "collected", seen_at=(T0 - 5 * H).isoformat())
        self.assertEqual(len(analytics.check_alerts(self.conn, cfg, now=T0)), 2)

    def test_weekly_reset_summary_once(self):
        cfg = self.cfg()
        add_run(self.conn, RESET - 2 * H, 85.0, local=600.0)
        add_run(self.conn, RESET - H, 87.0, local=620.0)
        self.send.reset_mock()
        nxt = RESET + dt.timedelta(days=7)
        add_run(self.conn, RESET + 0.1 * H, 0.0, resets=nxt)
        msgs = analytics.check_alerts(self.conn, cfg, now=RESET + 0.1 * H)
        self.assertIn("[default] Last week: 87% (known 62%, other 25%)", msgs)
        add_run(self.conn, RESET + 0.2 * H, 1.0, resets=nxt)
        self.assertFalse([m for m in analytics.check_alerts(self.conn, cfg, now=RESET + 0.2 * H)
                          if "Last week" in m])

    def test_no_summary_mid_week_or_on_early_reset(self):
        cfg = self.cfg()
        add_run(self.conn, T0, 40.0)
        add_run(self.conn, T0 + H, 41.0)
        self.assertFalse([m for m in analytics.check_alerts(self.conn, cfg, now=T0 + H) if "Last week" in m])
        add_run(self.conn, T0 + 2 * H, 0.0, resets=T0 + dt.timedelta(days=7))   # reset days early
        self.assertFalse([m for m in analytics.check_alerts(self.conn, cfg, now=T0 + 2 * H) if "Last week" in m])


if __name__ == "__main__":
    unittest.main()
