import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from usage_poller import config, db, mcp
from usage_poller.models import AccountWindow, UsageDay

try:
    from tests.helpers import add_run
except ImportError:  # run from inside tests/
    from helpers import add_run

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
RESET = dt.datetime(2026, 12, 22, 19, 0, tzinfo=UTC)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def seed(path):
    conn = db.connect(path)
    start = NOW - dt.timedelta(hours=4)
    for i, p in enumerate([50, 52, 54, 56, 58]):
        add_run(conn, start + dt.timedelta(hours=i), p, local=200.0 + 10 * i, resets=RESET,
                by_device={"laptop": 160.0 + 10 * i, "pi": 40.0})
    db.insert_account_windows(conn, [
        AccountWindow(ts=NOW.isoformat(), window="week", used_pct=58, resets_at=RESET.isoformat()),
        AccountWindow(ts=NOW.isoformat(), window="five_hour", used_pct=85, resets_at="2026-12-19T15:00:00+00:00")])
    db.upsert_usage(conn, [UsageDay("laptop", "claude_code", "2026-12-16", 150.0, tokens=1000),
                           UsageDay("laptop", "codex", "2026-12-17", 50.0, tokens=500),
                           UsageDay("pi", "claude_code", "2026-12-18", 40.0, tokens=100),
                           UsageDay("pi", "claude_code", "2026-12-01", 999.0)])      # previous week
    db.upsert_device(conn, "laptop", "Laptop", seen_at=NOW.isoformat())
    db.upsert_device(conn, "pi", "Pi", kind="pushed", seen_at=(NOW - dt.timedelta(hours=3)).isoformat())
    conn.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="up-mcp-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.db = os.path.join(self.dir, "t.db")
        self.cfg = config.load(data={"hub": {"db": self.db, "timezone": "UTC", "limit_usd": 1000},
                                     "accounts": [{"id": "default", "source": "none"},
                                                  {"id": "work", "source": "none"}],
                                     "alerts": {"notify": []}})
        self.srv = mcp.Server(mcp.Tools(cfg=self.cfg, now=NOW))

    def rpc(self, method, params=None, id_=1):
        msg = {"jsonrpc": "2.0", "id": id_, "method": method}
        if params is not None:
            msg["params"] = params
        return self.srv.handle(msg)

    def call(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})
        self.assertIn("result", r, r)
        res = r["result"]
        self.assertEqual(res["content"][0]["type"], "text")
        return res["isError"], json.loads(res["content"][0]["text"])


class ProtocolTest(Base):
    def test_initialize(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual(r["id"], 1)
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["result"]["capabilities"])
        self.assertEqual(r["result"]["serverInfo"]["name"], "usage-poller")
        r = self.rpc("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")

    def test_notifications_get_no_response(self):
        self.assertIsNone(self.srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertTrue(self.srv.initialized)
        self.assertIsNone(self.srv.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                           "params": {"requestId": 1}}))

    def test_ping_and_errors(self):
        self.assertEqual(self.rpc("ping", id_="a"), {"jsonrpc": "2.0", "id": "a", "result": {}})
        self.assertEqual(self.rpc("resources/list")["error"]["code"], mcp.METHOD_NOT_FOUND)
        self.assertEqual(json.loads(self.srv.handle_line("{nope"))["error"]["code"], mcp.PARSE_ERROR)
        self.assertEqual(self.srv.handle({"id": 3, "method": "ping"})["error"]["code"], mcp.INVALID_REQUEST)
        self.assertIsNone(self.srv.handle_line("   "))
        r = self.rpc("tools/call", {"name": "rm_rf", "arguments": {}})
        self.assertEqual(r["error"]["code"], mcp.INVALID_PARAMS)

    def test_tools_list(self):
        tools = self.rpc("tools/list")["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(names, ["get_usage_status", "get_device_usage", "get_usage_history", "should_i_wait"])
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertTrue(t["annotations"]["readOnlyHint"])
        wait = next(t for t in tools if t["name"] == "should_i_wait")
        self.assertEqual(wait["inputSchema"]["required"], ["estimated_cost_usd"])


class ToolsTest(Base):
    def setUp(self):
        super().setUp()
        seed(self.db)

    def test_status(self):
        err, d = self.call("get_usage_status")
        self.assertFalse(err)
        self.assertEqual(d["week_pct"], 58)
        self.assertEqual(d["local_pct"], 24.0)
        self.assertEqual(d["other_pct"], 34.0)
        self.assertEqual(d["other_usd"], 340.0)
        self.assertEqual(d["remaining_usd"], 420.0)
        self.assertEqual(d["five_hour_pct"], 85)
        self.assertEqual(d["forecast"]["hits_100_at"], "2026-12-20T09:00:00+00:00")
        self.assertEqual(d["hours_to_reset"], 79.0)

    def test_status_unknown_account_and_empty(self):
        err, d = self.call("get_usage_status", account="nope")
        self.assertTrue(err)
        self.assertIn("unknown account", d["error"])
        err, d = self.call("get_usage_status", account="work")
        self.assertFalse(err)
        self.assertIsNone(d["week_pct"])
        self.assertIn("no polls yet", d["note"])

    def test_device_usage(self):
        err, d = self.call("get_device_usage")
        self.assertFalse(err)
        self.assertEqual(d["since_local_date"], "2026-12-15")
        self.assertEqual(d["total_usd"], 240.0)
        laptop, pi = d["devices"]
        self.assertEqual((laptop["id"], laptop["week_usd"], laptop["by_source"]),
                         ("laptop", 200.0, {"claude_code": 150.0, "codex": 50.0}))
        self.assertEqual((pi["id"], pi["week_usd"], pi["kind"], pi["stale"]), ("pi", 40.0, "pushed", True))

    def test_history(self):
        err, d = self.call("get_usage_history", limit=5)
        self.assertFalse(err)
        polled = [w for w in d["weeks"] if w["polls"]]  # local-only weeks (no polls) may also appear
        self.assertEqual(len(polled), 1)
        self.assertEqual(polled[0]["final_account_pct"], 58)
        self.assertEqual(polled[0]["polls"], 5)
        self.assertTrue(all(w["final_account_pct"] is None for w in d["weeks"] if not w["polls"]))
        self.assertTrue(self.call("get_usage_history", limit=0)[0])

    def test_should_i_wait(self):
        err, d = self.call("should_i_wait", estimated_cost_usd=500)
        self.assertFalse(err)
        self.assertEqual((d["verdict"], d["fits"], d["remaining_usd"]), ("wait", False, 420.0))
        self.assertTrue(any("wait for the weekly reset" in r for r in d["reasoning"]))
        self.assertTrue(any("5-hour window is at 85%" in r for r in d["reasoning"]))
        # pace 2 pts/h * 79 h = way more than what's left -> tight
        self.assertEqual(self.call("should_i_wait", estimated_cost_usd=10)[1]["verdict"], "tight")
        for bad in (-1, "ten", True):
            err, d = self.call("should_i_wait", estimated_cost_usd=bad)
            self.assertTrue(err)
        self.assertTrue(self.call("should_i_wait")[0])

    def test_should_i_wait_logic(self):
        go = mcp.should_i_wait(50, 40, 1000, RESET.isoformat(), {"pace_pct_per_hour": 0.1}, NOW)
        self.assertEqual((go["verdict"], go["expected_other_usage_usd"], go["week_pct_after_job"]), ("go", 79.0, 45.0))
        tight = mcp.should_i_wait(500, 40, 1000, RESET.isoformat(), {"pace_pct_per_hour": 0.5}, NOW)
        self.assertEqual(tight["verdict"], "tight")
        no_reset = mcp.should_i_wait(50, 40, 1000, None, {}, NOW)
        self.assertEqual((no_reset["verdict"], no_reset["hours_to_reset"]), ("go", None))

    def test_missing_db(self):
        os.remove(self.db)
        err, d = self.call("get_usage_status")
        self.assertTrue(err)
        self.assertIn("database", d["error"])
        self.assertNotIn(self.dir, d["error"])  # no file paths in tool output

    def test_argument_validation(self):
        err, d = self.call("get_usage_status", acount="default")
        self.assertTrue(err)
        self.assertIn("unknown argument", d["error"])
        for bad in [{"account": 5}, {"account": ["default"]}, {"account": "x" * 500}]:
            err, d = self.call("get_device_usage", **bad)
            self.assertTrue(err, bad)
            self.assertLess(len(d["error"]), 200)
        for bad in [float("inf"), 1e30]:
            self.assertTrue(self.call("should_i_wait", estimated_cost_usd=bad)[0], bad)
        for bad in [0, 105, "3", True, 2.5]:
            self.assertTrue(self.call("get_usage_history", limit=bad)[0], bad)

    def test_tools_are_read_only(self):
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in mcp.TOOLS))
        conn = mcp.Tools(cfg=self.cfg).connect()
        try:
            with self.assertRaises(Exception):
                conn.execute("DELETE FROM poll_runs")
        finally:
            conn.close()

    def test_internal_errors_do_not_leak(self):
        from unittest import mock
        with mock.patch("usage_poller.analytics.status", side_effect=RuntimeError(f"boom at {self.db}")), \
                mock.patch("sys.stderr"):
            r = self.rpc("tools/call", {"name": "get_usage_status", "arguments": {}})
        self.assertEqual(r["error"]["message"], "internal error")
        self.assertNotIn(self.dir, json.dumps(r))
        with mock.patch("usage_poller.analytics.status", side_effect=sqlite3.OperationalError(f"x {self.db}")), \
                mock.patch("sys.stderr"):
            err, d = self.call("get_usage_status")
        self.assertTrue(err)
        self.assertNotIn(self.dir, d["error"])

    def test_read_only(self):
        before = os.path.getmtime(self.db), os.path.getsize(self.db)
        for name, args in [("get_usage_status", {}), ("get_device_usage", {}), ("get_usage_history", {}),
                           ("should_i_wait", {"estimated_cost_usd": 1})]:
            self.assertFalse(self.call(name, **args)[0], name)
        self.assertEqual((os.path.getmtime(self.db), os.path.getsize(self.db)), before)


class StdioTest(Base):
    def test_subprocess_session(self):
        seed(self.db)
        path = os.path.join(self.dir, "c.toml")
        with open(path, "w") as f:
            f.write(f'[hub]\ndb = "{self.db}"\nlimit_usd = 1000\n[account]\nsource = "none"\n')
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "should_i_wait", "arguments": {"estimated_cost_usd": 5000}}},
        ]
        p = subprocess.run([sys.executable, "-m", "usage_poller", "--config", path, "mcp"],
                           input="".join(json.dumps(m) + "\n" for m in lines) + "garbage\n",
                           capture_output=True, text=True, timeout=30, env={**os.environ, "PYTHONPATH": ROOT})
        self.assertEqual(p.returncode, 0, p.stderr)
        out = [json.loads(x) for x in p.stdout.splitlines()]
        self.assertEqual([o.get("id") for o in out], [1, 2, 3, None])
        self.assertEqual(out[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(len(out[1]["result"]["tools"]), 4)
        self.assertEqual(json.loads(out[2]["result"]["content"][0]["text"])["verdict"], "wait")
        self.assertEqual(out[3]["error"]["code"], mcp.PARSE_ERROR)


if __name__ == "__main__":
    unittest.main()
