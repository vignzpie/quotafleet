import datetime as dt
import http.client
import json
import os
import re
import shutil
import tempfile
import threading
import unittest

from usage_poller import db, server

NOW = dt.datetime(2026, 12, 19, 12, 0, tzinfo=dt.timezone.utc)
INGEST = "s3cret-ingest"
READ = "r3ad-token"


class _Srv:
    """A real server on an ephemeral port, backed by a seeded temp DB."""

    def __init__(self, **hub):
        self.dir = tempfile.mkdtemp(prefix="up-test-")
        self.cfg = server.demo_config(os.path.join(self.dir, "t.db"), **hub)
        conn = db.connect(self.cfg.db)
        self.seed = server.seed_demo(conn, now=NOW, past_weeks=3, local_only_weeks=1)
        conn.close()
        self.httpd = server.make_server(self.cfg, "127.0.0.1", 0, quiet=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def request(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            c.close()

    def get_json(self, path, **kw):
        status, headers, body = self.request("GET", path, **kw)
        return status, headers, json.loads(body) if body else None

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = _Srv(ingest_token=INGEST)

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_healthz(self):
        st, h, j = self.s.get_json("/healthz")
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"])
        self.assertTrue(h["Content-Type"].startswith("application/json"))

    def test_dashboard_and_static(self):
        st, h, body = self.s.request("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", h["Content-Type"])
        self.assertIn(b"/static/app.js", body)
        self.assertIn("default-src 'self'", h["Content-Security-Policy"])
        st, h, body = self.s.request("GET", "/static/app.js")
        self.assertEqual(st, 200)
        self.assertIn("javascript", h["Content-Type"])
        st, h, _ = self.s.request("GET", "/static/style.css")
        self.assertEqual(st, 200)
        self.assertIn("text/css", h["Content-Type"])

    def test_no_external_requests_in_web(self):
        for name in os.listdir(server.WEB_DIR):
            with open(os.path.join(server.WEB_DIR, name), encoding="utf-8") as f:
                text = f.read()
            self.assertIsNone(re.search(r"(src|href)=\"https?://|url\(\s*['\"]?https?://|@import", text), name)

    def test_security_headers_everywhere(self):
        for path in ["/", "/static/app.js", "/api/status", "/healthz", "/metrics", "/api/nope"]:
            st, h, _ = self.s.request("GET", path)
            self.assertEqual(h.get("X-Content-Type-Options"), "nosniff", path)
            self.assertEqual(h.get("X-Frame-Options"), "DENY", path)
            self.assertEqual(h.get("Referrer-Policy"), "no-referrer", path)
            self.assertIn("frame-ancestors 'none'", h.get("Content-Security-Policy", ""), path)
        _, h, _ = self.s.request("GET", "/")
        csp = h["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)

    def test_page_has_no_inline_script_or_style(self):
        with open(os.path.join(server.WEB_DIR, "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html))
        self.assertNotIn("<style", html)
        self.assertIsNone(re.search(r"\sstyle=|\son[a-z]+=", html))

    def test_dashboard_js_never_uses_html_sinks(self):
        with open(os.path.join(server.WEB_DIR, "app.js"), encoding="utf-8") as f:
            js = f.read()
        for sink in ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"]:
            self.assertNotIn(sink, js, sink)
        self.assertIsNone(re.search(r"setAttribute\(\s*[\"'](on|style|src|xlink)", js))
        hrefs = re.findall(r"setAttribute\(\s*[\"']href[\"'],\s*([^)]*)", js)
        self.assertTrue(all(h.startswith('"data:image/svg+xml,"') for h in hrefs), hrefs)  # favicon only

    def test_get_with_body_closes_connection(self):
        c = http.client.HTTPConnection("127.0.0.1", self.s.port, timeout=10)
        try:
            c.request("GET", "/healthz", body=b"GET /api/devices HTTP/1.1\r\n\r\n",
                      headers={"Content-Length": "30"})
            r = c.getresponse()
            r.read()
            self.assertEqual(r.getheader("Connection"), "close")
        finally:
            c.close()

    def test_request_timeout_set(self):
        self.assertTrue(0 < server.Handler.timeout <= 60)

    def test_path_traversal_blocked(self):
        for p in ["/static/..%5cserver.py", "/static/%5c..%5cserver.py", "/static/..\\server.py",
                  "/static/.%2e/server.py", "/static/%2e%2e%2f%2e%2e%2fREADME.md", "/static/./app.js",
                  "/static/%252e%252e/server.py", "/static/.hidden", "//static/../server.py", "/static/a//app.js",
"/static/../server.py", "/static/%2e%2e/server.py", "/static/..%2fserver.py",
                  "/static/%2e%2e%2f%2e%2e%2fpyproject.toml", "/static//etc/passwd", "/static/%2fetc%2fpasswd",
                  "/static/../../tests/test_server.py", "/static/", "/static/nope.js", "/static/a%00.js"]:
            st, _, body = self.s.request("GET", p)
            self.assertEqual(st, 404, p)
            self.assertNotIn(b"import", body, p)

    def test_status(self):
        st, h, j = self.s.get_json("/api/status")
        self.assertEqual(st, 200)
        self.assertEqual(h.get("Cache-Control"), "no-store")
        d = j["default"]
        for k in ["account", "now", "latest", "limit_usd", "limit_source", "forecast", "calibration",
                  "windows", "devices", "anomalies", "alerts"]:
            self.assertIn(k, d)
        self.assertEqual(d["limit_usd"], server.DEMO_LIMIT)
        self.assertIn("week", d["windows"])
        self.assertIn("five_hour", d["windows"])
        ids = {x["id"] for x in d["devices"]}
        self.assertTrue({x[0] for x in server.DEMO_DEVICES} <= ids)
        self.assertIsNotNone(d["latest"]["account_pct"])

    def test_runs_and_downsample(self):
        st, _, rows = self.s.get_json("/api/runs")
        self.assertEqual(st, 200)
        self.assertGreater(len(rows), 50)
        self.assertEqual(rows, sorted(rows, key=lambda r: r["ts"]))
        st, _, few = self.s.get_json("/api/runs?limit=7")
        self.assertEqual(len(few), 7)
        self.assertEqual(few[-1]["ts"], rows[-1]["ts"])
        self.assertEqual(few[0]["ts"], rows[0]["ts"])
        st, _, cur = self.s.get_json("/api/runs?since=" + self.s.seed["week_start"].replace("+", "%2B"))
        self.assertTrue(all(r["ts"] >= self.s.seed["week_start"] for r in cur))
        self.assertLess(len(cur), len(rows))
        self.assertEqual(self.s.get_json("/api/runs?limit=abc")[0], 400)
        self.assertEqual(self.s.get_json("/api/runs?account=nobody")[0], 404)

    def test_downsample_unit(self):
        rows = list(range(10_001))
        out = server.downsample(rows, 2000)
        self.assertEqual(len(out), 2000)
        self.assertEqual(out[0], 0)
        self.assertEqual(out[-1], 10_000)
        self.assertEqual(server.downsample([1, 2, 3], 10), [1, 2, 3])

    def test_daily_filters(self):
        st, _, rows = self.s.get_json("/api/daily?since=2026-12-10&until=2026-12-12&device=laptop")
        self.assertEqual(st, 200)
        self.assertTrue(rows)
        self.assertTrue(all(r["device"] == "laptop" and "2026-12-10" <= r["date"] <= "2026-12-12" for r in rows))

    def test_daily_group_source(self):
        q = "/api/daily?since=2026-12-10&until=2026-12-12"
        _, _, raw = self.s.get_json(q)
        st, _, rows = self.s.get_json(q + "&group=source")
        self.assertEqual(st, 200)
        self.assertTrue(rows)
        keys = [(r["date"], r["source"]) for r in rows]
        self.assertEqual(keys, sorted(set(keys)))  # one row per (date, source), sorted
        self.assertIn("hermes:research", {r["source"] for r in rows})
        for r in rows:
            self.assertNotIn("device", r)
            want = [x for x in raw if x["date"] == r["date"] and x["source"] == r["source"]]
            self.assertAlmostEqual(r["cost_usd"], sum(x["cost_usd"] for x in want), places=2)
            self.assertEqual(r["tokens"], sum(x["tokens"] for x in want))
            self.assertEqual(sorted(r["devices"]), sorted({x["device"] for x in want}))
        # research runs on two devices, so its rows aggregate across them
        self.assertTrue(any(len(r["devices"]) > 1 for r in rows if r["source"] == "hermes:research"))

    def test_daily_group_device_and_filters(self):
        st, _, rows = self.s.get_json("/api/daily?since=2026-12-10&until=2026-12-12&group=device")
        self.assertEqual(st, 200)
        keys = [(r["date"], r["device"]) for r in rows]
        self.assertEqual(keys, sorted(set(keys)))
        lap = [r for r in rows if r["device"] == "laptop"]
        self.assertEqual(sorted(lap[0]["sources"]), ["claude_code", "hermes:default", "hermes:research"])
        _, _, only = self.s.get_json("/api/daily?since=2026-12-10&until=2026-12-12&group=source&device=pi")
        self.assertEqual({r["source"] for r in only}, {"hermes:research"})
        self.assertEqual(self.s.get_json("/api/daily?group=model")[0], 400)

    def test_daily_grouped_unit(self):
        rows = [{"date": "2026-12-01", "device": "a", "source": "x", "cost_usd": 1.0, "tokens": 5, "sessions": 1},
                {"date": "2026-12-01", "device": "b", "source": "x", "cost_usd": 2.5, "tokens": 1, "sessions": 2},
                {"date": "2026-12-01", "device": "a", "source": "y", "cost_usd": 0.5}]
        out = server.daily_grouped(rows, "source")
        self.assertEqual([(r["source"], r["cost_usd"], r["tokens"], r["devices"]) for r in out],
                         [("x", 3.5, 6, ["a", "b"]), ("y", 0.5, 0, ["a"])])
        self.assertEqual([(r["device"], r["cost_usd"]) for r in server.daily_grouped(rows, "device")],
                         [("a", 1.5), ("b", 2.5)])
        self.assertEqual(server.daily_grouped([], "device"), [])

    def test_status_week_sources_alerts(self):
        _, _, j = self.s.get_json("/api/status")
        self.assertEqual(set(j), {"default", "work"})  # demo has a second account
        d = j["default"]
        self.assertEqual(d["week"]["basis"], "poll")
        self.assertEqual(d["week"]["resets_at"], self.s.seed["resets_at"])
        self.assertEqual(d["week"]["start_date"], self.s.seed["week_start"][:10])
        lap = next(x for x in d["devices"] if x["id"] == "laptop")
        self.assertEqual(set(lap["sources"]), {"claude_code", "hermes:research", "hermes:default"})
        self.assertAlmostEqual(sum(lap["sources"].values()), lap["week_usd"], delta=0.05)
        self.assertNotEqual(j["work"]["week"]["resets_at"], d["week"]["resets_at"])
        self.assertTrue(d["alerts"])
        for a in d["alerts"]:
            self.assertIn("kind", a)
            self.assertEqual(a["suppressed"], a["message"].startswith("("))
        # analytics drops "(covered by …)" placeholders at the source, so none should reach the page
        self.assertFalse(any(a["suppressed"] for a in d["alerts"]))

    def test_weeks_local_only(self):
        _, _, weeks = self.s.get_json("/api/weeks")
        local = [w for w in weeks if w.get("final_account_pct") is None]
        self.assertGreaterEqual(len(local), 1)  # seeded weeks with usage but no account %
        self.assertEqual(weeks[-1], local[-1])   # the oldest week is local-only
        self.assertTrue(all(w["local_usd"] > 0 and not w.get("polls") for w in local))
        keys = [w["resets_at"] for w in weeks]
        self.assertEqual(keys, sorted(keys, reverse=True))
        self.assertEqual(len(set(keys)), len(keys))

    def test_account_series(self):
        st, _, rows = self.s.get_json("/api/account?window=five_hour")
        self.assertEqual(st, 200)
        self.assertEqual(len(rows), 1)
        st, _, rows = self.s.get_json("/api/account")
        self.assertGreater(len(rows), 10)

    def test_devices_and_weeks(self):
        st, _, devs = self.s.get_json("/api/devices")
        self.assertEqual(st, 200)
        self.assertEqual(len(devs), len(server.DEMO_DEVICES))
        st, _, weeks = self.s.get_json("/api/weeks")
        self.assertEqual(st, 200)
        self.assertEqual(sum(w.get("final_account_pct") is not None for w in weeks), 3)  # current + 2 polled past weeks
        self.assertEqual(weeks[0]["resets_at"], self.s.seed["resets_at"])
        for k in ["week_start", "resets_at", "final_account_pct", "local_usd", "local_pct", "other_pct"]:
            self.assertIn(k, weeks[0])

    def test_config_hides_tokens(self):
        st, _, j = self.s.get_json("/api/config")
        self.assertEqual(st, 200)
        self.assertTrue(j["ingest_enabled"])
        blob = json.dumps(j)
        for path in ["/api/status", "/api/config", "/metrics", "/"]:
            blob += self.s.request("GET", path)[2].decode()
        self.assertNotIn(INGEST, blob)

    def test_metrics_format(self):
        st, h, body = self.s.request("GET", "/metrics")
        self.assertEqual(st, 200)
        self.assertTrue(h["Content-Type"].startswith("text/plain; version=0.0.4"))
        text = body.decode()
        sample = re.compile(r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{([a-zA-Z_][a-zA-Z0-9_]*="([^"\\]|\\.)*",?)*\})? '
                            r'(-?[0-9.eE+-]+|NaN|[+-]Inf)$')
        for line in text.strip().splitlines():
            if line.startswith("#"):
                self.assertRegex(line, r"^# (HELP|TYPE) usage_poller_\w+ .+$")
            else:
                self.assertRegex(line, sample)
        for name in ["usage_poller_account_pct", "usage_poller_local_pct", "usage_poller_other_pct",
                     "usage_poller_forecast_hours_to_100"]:
            self.assertIn(f"# TYPE {name} gauge", text)
        self.assertRegex(text, r'usage_poller_account_pct\{account="default"\} \d')
        self.assertRegex(text, r'usage_poller_device_week_usd\{account="default",device="laptop"\} \d')

    # ----- ingest
    def _payload(self, dev="pushy"):
        return {"version": 1, "device": {"id": dev, "name": "Pushy"},
                "usage_daily": [{"device": "laptop", "source": "claude_code", "date": "2026-12-18", "cost_usd": 3.5}]}

    def _post(self, body, token=INGEST, ctype="application/json"):
        h = {"Content-Type": ctype}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        return self.s.request("POST", "/api/ingest", body=body, headers=h)

    def test_ingest_ok(self):
        st, _, body = self._post(json.dumps(self._payload()).encode())
        self.assertEqual(st, 200, body)
        j = json.loads(body)
        self.assertEqual(j["device"], "pushy")
        self.assertEqual(j["usage_rows"], 1)
        _, _, rows = self.s.get_json("/api/daily?device=pushy")
        self.assertEqual(len(rows), 1)  # row forced onto the pushing device, not "laptop"
        _, _, devs = self.s.get_json("/api/devices")
        self.assertEqual(next(d for d in devs if d["id"] == "pushy")["kind"], "pushed")

    def test_ingest_auth(self):
        body = json.dumps(self._payload("intruder")).encode()
        self.assertEqual(self._post(body, token="wrong")[0], 401)
        self.assertEqual(self._post(body, token=None)[0], 401)
        self.assertEqual(self._post(body, token="")[0], 401)
        st, _, _ = self.s.request("POST", "/api/ingest", body=body, headers={"Authorization": "Basic " + INGEST})
        self.assertEqual(st, 401)
        _, _, rows = self.s.get_json("/api/daily?device=intruder")
        self.assertEqual(rows, [])

    def test_ingest_bad_bodies(self):
        self.assertEqual(self._post(b"{not json")[0], 400)
        self.assertEqual(self._post(b"[1,2]")[0], 400)
        self.assertEqual(self._post(json.dumps({"version": 99, "device": {"id": "x"}}).encode())[0], 400)
        self.assertEqual(self._post(json.dumps({"version": 1}).encode())[0], 400)
        bad_date = self._payload(); bad_date["usage_daily"][0]["date"] = "yesterday"
        self.assertEqual(self._post(json.dumps(bad_date).encode())[0], 400)

    def test_ingest_oversize(self):
        big = b'{"pad":"' + b"x" * (server.MAX_BODY + 10) + b'"}'
        try:
            st = self._post(big)[0]
        except (ConnectionResetError, BrokenPipeError):
            st = 413  # server may close before the whole body is sent; acceptable
        self.assertEqual(st, 413)
        # server still alive afterwards
        self.assertEqual(self.s.get_json("/healthz")[0], 200)

    def _raw(self, data: bytes) -> bytes:
        """Send raw bytes (for framing tests http.client won't produce) and return the response."""
        import socket
        with socket.create_connection(("127.0.0.1", self.s.port), timeout=10) as sock:
            sock.sendall(data)
            out = b""
            while True:
                b = sock.recv(65536)
                if not b:
                    return out
                out += b

    def test_ingest_chunked_and_missing_length_rejected(self):
        body = json.dumps(self._payload("chunky")).encode()
        chunked = (b"POST /api/ingest HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + INGEST.encode() +
                   b"\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n" +
                   f"{len(body):x}".encode() + b"\r\n" + body + b"\r\n0\r\n\r\n")
        self.assertIn(b" 411 ", self._raw(chunked).split(b"\r\n")[0])
        smuggle = chunked.replace(b"Transfer-Encoding", b"Content-Length: 5\r\nTransfer-Encoding")
        self.assertIn(b" 411 ", self._raw(smuggle).split(b"\r\n")[0])
        nolen = (b"POST /api/ingest HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + INGEST.encode() +
                 b"\r\nConnection: close\r\n\r\n" + body)
        self.assertIn(b" 411 ", self._raw(nolen).split(b"\r\n")[0])
        dup = nolen.replace(b"Connection", f"Content-Length: {len(body)}\r\nContent-Length: 1\r\nConnection".encode())
        self.assertIn(b" 411 ", self._raw(dup).split(b"\r\n")[0])
        _, _, rows = self.s.get_json("/api/daily?device=chunky")
        self.assertEqual(rows, [])

    def test_ingest_rejects_nan_and_collected_devices(self):
        body = json.dumps(self._payload("nanny")).replace("3.5", "NaN").encode()
        self.assertEqual(self._post(body)[0], 400)
        st, _, body = self._post(json.dumps(self._payload("laptop")).encode())  # demo: collected by the hub
        self.assertEqual(st, 403, body)
        self.assertEqual(self._post(json.dumps(self._payload("work-laptop")).encode())[0], 200)  # remote = true

    def test_ingest_ignores_cookie_and_query_auth(self):
        body = json.dumps(self._payload("csrf")).encode()
        st, _, _ = self.s.request("POST", "/api/ingest", body=body,
                                  headers={"Cookie": f"{server.COOKIE}={INGEST}", "Content-Type": "text/plain"})
        self.assertEqual(st, 401)
        st, _, _ = self.s.request("POST", f"/api/ingest?token={INGEST}", body=body)
        self.assertEqual(st, 401)

    def test_unknown_routes(self):
        self.assertEqual(self.s.request("GET", "/api/nope")[0], 404)
        self.assertEqual(self.s.request("POST", "/api/status", body=b"{}")[0], 404)


class NoIngestTokenTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("USAGE_POLLER_TOKEN", None)
        self.s = _Srv()

    def tearDown(self):
        self.s.close()

    def test_ingest_disabled_is_404(self):
        st, _, _ = self.s.request("POST", "/api/ingest", body=b"{}", headers={"Authorization": "Bearer x"})
        self.assertEqual(st, 404)


class DeviceTokenTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("USAGE_POLLER_TOKEN", None)
        self.s = _Srv(device_tokens={"work-laptop": "wl-token", "desktop": "dt-token"})

    def tearDown(self):
        self.s.close()

    def post(self, dev, token):
        body = json.dumps({"version": 1, "device": {"id": dev},
                           "usage_daily": [{"source": "codex", "date": "2026-12-18", "cost_usd": 1.0}]}).encode()
        return self.s.request("POST", "/api/ingest", body=body,
                              headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})[0]

    def test_device_token_only_pushes_as_its_device(self):
        self.assertEqual(self.post("work-laptop", "wl-token"), 200)
        self.assertEqual(self.post("desktop", "wl-token"), 403)
        self.assertEqual(self.post("desktop", "dt-token"), 200)
        self.assertEqual(self.post("desktop", "nope"), 401)


class ReadTokenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = _Srv(read_token=READ)

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_requires_token(self):
        for p in ["/", "/static/app.js", "/api/status", "/api/runs", "/metrics", "/api/weeks"]:
            self.assertEqual(self.s.request("GET", p)[0], 401, p)
            self.assertEqual(self.s.request("GET", p, headers={"Authorization": "Bearer nope"})[0], 401, p)

    def test_healthz_is_open(self):
        self.assertEqual(self.s.request("GET", "/healthz")[0], 200)

    def test_bearer_query_and_cookie(self):
        self.assertEqual(self.s.request("GET", "/api/status", headers={"Authorization": f"Bearer {READ}"})[0], 200)
        st, h, _ = self.s.request("GET", f"/?token={READ}")
        self.assertEqual(st, 200)
        cookie = h.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertEqual(self.s.request("GET", "/static/app.js", headers={"Cookie": cookie.split(";")[0]})[0], 200)
        self.assertEqual(self.s.request("GET", "/api/status?token=wrong")[0], 401)

    def test_cookie_flags_and_token_never_echoed(self):
        st, h, body = self.s.request("GET", f"/api/config?token={READ}")
        self.assertEqual(st, 200)
        cookie = h["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        self.assertNotIn("Secure", cookie)  # plain http: a Secure cookie would never come back
        self.assertNotIn(READ, cookie)
        self.assertNotIn(READ.encode(), body)
        _, h, _ = self.s.request("GET", f"/?token={READ}", headers={"X-Forwarded-Proto": "https"})
        self.assertIn("; Secure", h["Set-Cookie"])
        # the raw token is not a valid cookie, and the cookie is not a valid Bearer token
        self.assertEqual(self.s.request("GET", "/api/status", headers={"Cookie": f"{server.COOKIE}={READ}"})[0], 401)
        val = server.cookie_value(READ)
        self.assertEqual(self.s.request("GET", "/api/status", headers={"Authorization": f"Bearer {val}"})[0], 401)
        self.assertEqual(self.s.request("GET", "/api/status", headers={"Cookie": f"{server.COOKIE}={val}"})[0], 200)

    def test_token_redacted_from_log(self):
        import io
        from unittest import mock
        h = server.Handler.__new__(server.Handler)
        h.client_address = ("127.0.0.1", 1)
        buf = io.StringIO()
        with mock.patch.object(server.sys, "stderr", buf):
            h.log_message('"%s" %s %s', f"GET /?a=1&token={READ}&b=2 HTTP/1.1", "200", "-")
        self.assertNotIn(READ, buf.getvalue())
        self.assertIn("token=[redacted]&b=2", buf.getvalue())


class BindWarningTest(unittest.TestCase):
    def test_warns_on_all_interfaces_without_read_token(self):
        cfg = server.demo_config(":memory:")
        self.assertEqual(server.bind_warnings(cfg, "127.0.0.1"), [])
        self.assertEqual(server.bind_warnings(cfg, "::1"), [])
        self.assertTrue(server.bind_warnings(cfg, "0.0.0.0"))
        self.assertTrue(server.bind_warnings(cfg, "::"))
        self.assertEqual(server.bind_warnings(server.demo_config(":memory:", read_token="x"), "0.0.0.0"), [])

    def test_default_listen_is_loopback(self):
        from usage_poller import config
        self.assertTrue(config.load(data={}).listen.startswith("127.0.0.1:"))


class StatusFallbackTest(unittest.TestCase):
    def test_empty_db(self):
        cfg = server.demo_config(":memory:")
        conn = db.connect(":memory:")
        st = server.status(conn, cfg, "default")
        self.assertIsNone(st["latest"])
        self.assertEqual(st["forecast"], {})
        self.assertEqual(st["windows"], {})
        self.assertEqual(len(st["devices"]), len(server.DEMO_DEVICES))
        self.assertTrue(all(d["stale"] for d in st["devices"]))
        self.assertEqual(server.weeks(conn, cfg, "default"), [])
        self.assertIn("# TYPE usage_poller_account_pct gauge", server.metrics_text(conn, cfg))
        conn.close()


class NoPollsTest(unittest.TestCase):
    """Daily usage but no poll yet: the week and device $ still come from usage_daily."""

    def test_week_from_daily(self):
        cfg = server.demo_config(":memory:")
        conn = db.connect(":memory:")
        info = server.seed_demo(conn, now=NOW, past_weeks=1, polls=False)
        self.assertEqual(info["runs"], 0)
        st = server.status(conn, cfg, "default")
        self.assertIsNone(st["latest"])
        wk = st["week"]
        self.assertEqual(wk["basis"], "rolling")
        self.assertIsNone(wk["resets_at"])
        lap = next(x for x in st["devices"] if x["id"] == "laptop")
        self.assertGreater(lap["week_usd"], 0)
        self.assertAlmostEqual(sum(lap["sources"].values()), lap["week_usd"], delta=0.05)
        conn.close()

    def test_week_bounds_roll_forward(self):
        cfg = server.demo_config(":memory:")
        conn = db.connect(":memory:")
        now = server._now().replace(microsecond=0)
        old = now - dt.timedelta(days=15, hours=1)
        conn.execute("INSERT INTO poll_runs (ts, account, week_start, resets_at, account_pct, local_usd, limit_usd, "
                     "local_pct) VALUES (?,?,?,?,?,?,?,?)",
                     (server._iso(old - dt.timedelta(days=1)), "default", server._iso(old - dt.timedelta(days=7)),
                      server._iso(old), 10.0, 1.0, 100.0, 1.0))
        wk = server._week_bounds(conn, cfg, "default", None, {}, now)
        self.assertEqual(wk["basis"], "inferred")
        r = server._parse_ts(wk["resets_at"])
        self.assertTrue(now < r <= now + dt.timedelta(days=7))
        self.assertEqual(round((r - old).total_seconds()) % (7 * 86400), 0)
        conn.close()


if __name__ == "__main__":
    unittest.main()
