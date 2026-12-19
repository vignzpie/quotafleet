import io
import json
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from usage_poller import alerts, db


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


if __name__ == "__main__":
    unittest.main()
