import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

from usage_poller import agent, config
from usage_poller.models import AccountWindow, UsageDay


def make_cfg(**agent_opts):
    return config.load(data={
        "hub": {"db": ":memory:", "timezone": "UTC", "ingest_token": "tok-123"},
        "account": {"source": "none"},
        "devices": [{"id": "laptop", "name": "Laptop", "remote": True,
                     "sources": [{"type": "claude_code", "dir": "~/.claude"}]}],
        "agent": {"hub_url": "http://127.0.0.1:9/", "device": "laptop", **agent_opts},
    })


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeSource:
    def __init__(self, rows, warns=()):
        self.rows, self.warns = rows, list(warns)

    def collect(self, since):
        self.since = since
        return list(self.rows), list(self.warns)


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name, "HOME": self.tmp.name})
        self.env.start()
        os.environ.pop("USAGE_POLLER_TOKEN", None)
        self.sleep = mock.patch.object(agent, "_sleep", lambda s: None)
        self.sleep.start()
        self.rows = [UsageDay("whatever", "claude_code", "2026-12-18", 12.5, 100)]
        self.src = FakeSource(self.rows)
        self.make = mock.patch("usage_poller.sources.make", return_value=self.src)
        self.make.start()
        self.calls = []

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def spool(self):
        return agent._spool_files(agent.spool_dir())

    def ok_open(self, req, timeout):
        self.calls.append(req)
        return FakeResp(b'{"device": "laptop", "usage_rows": 1}')

    def down_open(self, req, timeout):
        self.calls.append(req)
        raise urllib.error.URLError(ConnectionRefusedError(61, "refused"))

    def test_push_sends_payload_with_bearer(self):
        with mock.patch.object(agent, "_urlopen", self.ok_open):
            r = agent.push(make_cfg())
        self.assertTrue(r["ok"])
        self.assertEqual(r["rows"], 1)
        self.assertEqual(len(self.calls), 1)
        req = self.calls[0]
        self.assertEqual(req.full_url, "http://127.0.0.1:9/api/ingest")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer tok-123")
        body = json.loads(req.data)
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["device"]["id"], "laptop")
        self.assertEqual(body["usage_daily"][0]["device"], "laptop")  # forced to this device
        self.assertEqual(body["account_windows"], [])
        self.assertEqual(set(body), {"version", "device", "usage_daily", "account_windows"})
        self.assertNotIn("tok-123", req.data.decode())  # the token is only in the header
        self.assertEqual(self.spool(), [])

    def test_days_option_sets_since(self):
        import datetime as dt
        with mock.patch.object(agent, "_urlopen", self.ok_open):
            agent.push(make_cfg(days=3))
        want = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).date().isoformat()
        self.assertEqual(self.src.since, want)

    def test_unreachable_retries_then_spools(self):
        with mock.patch.object(agent, "_urlopen", self.down_open):
            r = agent.push(make_cfg())
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.calls), 1 + agent.RETRIES)
        self.assertIn("unreachable", r["error"])
        files = self.spool()
        self.assertEqual(len(files), 1)
        self.assertEqual(oct(os.stat(files[0]).st_mode & 0o777), "0o600")
        with open(files[0]) as f:
            self.assertEqual(json.load(f)["device"]["id"], "laptop")

    def test_spool_sent_first_oldest_first_then_deleted(self):
        cfg = make_cfg()
        with mock.patch.object(agent, "_urlopen", self.down_open):
            agent.push(cfg, payload={"version": 1, "device": {"id": "laptop"}, "usage_daily": [{"n": 1}]})
            agent.push(cfg, payload={"version": 1, "device": {"id": "laptop"}, "usage_daily": [{"n": 2}]})
        self.assertEqual(len(self.spool()), 2)
        self.calls = []
        with mock.patch.object(agent, "_urlopen", self.ok_open):
            r = agent.push(cfg)
        self.assertTrue(r["ok"])
        self.assertEqual(r["spool_sent"], 2)
        self.assertEqual(r["spool_pending"], 0)
        sent = [json.loads(c.data)["usage_daily"] for c in self.calls]
        self.assertEqual(sent[0], [{"n": 1}])
        self.assertEqual(sent[1], [{"n": 2}])
        self.assertEqual(sent[2][0]["cost_usd"], 12.5)
        self.assertEqual(self.spool(), [])

    def test_hub_down_midway_keeps_rest_of_spool(self):
        cfg = make_cfg()
        with mock.patch.object(agent, "_urlopen", self.down_open):
            agent.push(cfg); agent.push(cfg)
        n = {"i": 0}

        def flaky(req, timeout):
            n["i"] += 1
            if n["i"] == 1:
                return FakeResp(b"{}")
            raise urllib.error.URLError("down")
        with mock.patch.object(agent, "_urlopen", flaky):
            r = agent.push(cfg)
        self.assertEqual(r["spool_sent"], 1)
        self.assertFalse(r["sent"])
        self.assertEqual(r["spool_pending"], 2)  # one old + this run's

    def test_transient_http_retried(self):
        n = {"i": 0}

        def once503(req, timeout):
            n["i"] += 1
            if n["i"] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, None)
            return FakeResp(b"{}")
        with mock.patch.object(agent, "_urlopen", once503):
            r = agent.push(make_cfg())
        self.assertTrue(r["ok"])
        self.assertEqual(n["i"], 2)

    def test_bad_request_not_spooled_or_retried(self):
        def bad(req, timeout):
            self.calls.append(req)
            raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, None)
        with mock.patch.object(agent, "_urlopen", bad):
            r = agent.push(make_cfg())
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.spool(), [])

    def test_unauthorized_spools_for_later(self):
        def denied(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        with mock.patch.object(agent, "_urlopen", denied):
            r = agent.push(make_cfg())
        self.assertIn("401", r["error"])
        self.assertEqual(len(self.spool()), 1)

    def test_corrupt_spool_file_set_aside(self):
        d = agent.spool_dir(); os.makedirs(d)
        with open(os.path.join(d, "0000-bad.json"), "w") as f:
            f.write("{not json")
        with mock.patch.object(agent, "_urlopen", self.ok_open):
            r = agent.push(make_cfg())
        self.assertTrue(r["ok"])
        self.assertEqual(r["spool_rejected"], 1)
        self.assertTrue(os.path.exists(os.path.join(d, "0000-bad.json.rejected")))

    def test_spool_is_capped(self):
        with mock.patch.object(agent, "SPOOL_MAX_FILES", 3), mock.patch.object(agent, "_urlopen", self.down_open):
            for _ in range(5):
                agent.push(make_cfg())
        self.assertEqual(len(self.spool()), 3)

    def test_account_windows_only_when_enabled(self):
        win = AccountWindow("2026-12-19T00:00:00+00:00", "week", 40.0, None)
        with mock.patch("usage_poller.account.fetch", return_value=[win]) as fetch, \
                mock.patch.object(agent, "_urlopen", self.ok_open):
            agent.push(make_cfg())
            fetch.assert_not_called()
            r = agent.push(make_cfg(account=True))
        self.assertEqual(r["account_windows"], 1)
        self.assertEqual(json.loads(self.calls[-1].data)["account_windows"][0]["used_pct"], 40.0)

    def test_source_failure_is_a_warning(self):
        class Boom:
            def collect(self, since):
                raise RuntimeError("ccusage missing")
        with mock.patch("usage_poller.sources.make", return_value=Boom()), \
                mock.patch.object(agent, "_urlopen", self.ok_open):
            r = agent.push(make_cfg())
        self.assertTrue(r["ok"])
        self.assertEqual(r["rows"], 0)
        self.assertTrue(any("ccusage missing" in w for w in r["warnings"]))

    def test_token_sources(self):
        cfg = make_cfg(token="agent-tok")
        with mock.patch.object(agent, "_urlopen", self.ok_open):
            agent.push(cfg)
        self.assertEqual(self.calls[-1].get_header("Authorization"), "Bearer agent-tok")
        cfg = make_cfg(); cfg.ingest_token = None
        with self.assertRaises(ValueError):
            agent.push(cfg)
        with mock.patch.dict(os.environ, {"USAGE_POLLER_TOKEN": "env-tok"}), \
                mock.patch.object(agent, "_urlopen", self.ok_open):
            agent.push(cfg)
        self.assertEqual(self.calls[-1].get_header("Authorization"), "Bearer env-tok")

    def test_requires_hub_and_device(self):
        cfg = make_cfg(); cfg.hub_url = None
        with self.assertRaises(ValueError):
            agent.push(cfg)
        cfg = make_cfg(); cfg.this_device = None
        with self.assertRaises(ValueError):
            agent.push(cfg)

    def test_plain_http_to_other_host_warns(self):
        cfg = make_cfg(); cfg.hub_url = "http://hub.example:8787"
        with mock.patch.object(agent, "_urlopen", self.ok_open):
            r = agent.push(cfg)
        self.assertTrue(any("plain http" in w for w in r["warnings"]))

    def test_hub_url_validation_and_http_warning(self):
        self.assertEqual(agent.check_hub_url("https://hub.example:8787/")[0], "https://hub.example:8787/api/ingest")
        self.assertEqual(agent.check_hub_url("https://hub.example/")[1], [])
        for local in ["http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787", "http://127.0.0.2"]:
            self.assertEqual(agent.check_hub_url(local)[1], [], local)
        for remote in ["http://hub.local:8787", "http://localhost.evil.example", "http://10.0.0.2:8787",
                       "http://evil.example/x"]:
            self.assertTrue(agent.check_hub_url(remote)[1], remote)
        for bad in ["file:///etc/passwd", "ftp://hub", "hub.local:8787", "http://", "http://u:p@hub/",
                    "http://hub/?a=://127.0.0.1"]:
            with self.assertRaises(ValueError, msg=bad):
                agent.check_hub_url(bad)

    def test_tls_verified_and_no_redirect_in_opener(self):
        https = [h for h in agent._opener.handlers if isinstance(h, agent.urllib.request.HTTPSHandler)]
        self.assertTrue(https)
        ctx = https[0]._context
        self.assertEqual(ctx.verify_mode, agent.ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertTrue(any(isinstance(h, agent._NoRedirect) for h in agent._opener.handlers))

    def test_redirect_response_is_not_followed_with_token(self):
        import http.server
        import threading
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append((self.path, self.headers.get("Authorization")))
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(307 if self.path == "/api/ingest" else 200)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with self.assertRaises(agent.PushError) as cm:
                agent._post(f"http://127.0.0.1:{srv.server_address[1]}/api/ingest", "tok-123", b"{}")
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(cm.exception.status, 307)
        self.assertEqual([p for p, _ in hits], ["/api/ingest"])

    def test_spool_files_are_private(self):
        path = agent._spool_write(agent.spool_dir(), {"version": 1})
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(agent.spool_dir()).st_mode & 0o777, 0o700)

    def test_account_fetch_gets_cfg(self):
        with mock.patch("usage_poller.account.fetch", return_value=[]) as fetch, \
                mock.patch.object(agent, "_urlopen", self.ok_open):
            cfg = make_cfg(account=True)
            agent.push(cfg)
        self.assertIs(fetch.call_args[0][1], cfg)

    def test_redirects_not_followed(self):
        h = agent._NoRedirect()
        self.assertIsNone(h.redirect_request(None, None, 302, "", {}, "http://elsewhere/"))


if __name__ == "__main__":
    unittest.main()
