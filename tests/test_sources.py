import os
import shlex
import subprocess
import unittest
from unittest import mock

from usage_poller import config, db, poller, sources
from usage_poller.sources import ccusage
from usage_poller.sources.ccusage_agent import CcusageAgentSource
from usage_poller.sources.claude_code import ClaudeCodeSource

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture(name):
    with open(os.path.join(FIX, name)) as f:
        return f.read()


def cfg(devices=None):
    return config.load(data={"hub": {"db": ":memory:", "timezone": "America/New_York", "limit_usd": 1000},
                             "account": {"source": "none"},
                             "devices": devices or [{"id": "a", "sources": []}]})


def done(stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr=stderr)


class ParseDailyTest(unittest.TestCase):
    def test_claude_shape(self):
        rows, warns = ccusage.parse_daily(fixture("ccusage_claude_daily.json"), "mac", "claude_code")
        self.assertEqual(warns, [])
        self.assertEqual([r.date for r in rows], ["2026-12-18", "2026-12-19"])
        self.assertEqual(rows[0].cost_usd, 5.0)
        self.assertEqual(rows[0].tokens, 22100)
        self.assertEqual(rows[0].models, {"claude-opus-5-5": 4.25, "claude-haiku-5-5": 0.75})
        self.assertEqual(rows[1].cost_usd, 2.1235)

    def test_codex_shape(self):
        rows, _ = ccusage.parse_daily(fixture("ccusage_codex_daily.json"), "mac", "codex")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].cost_usd, 0.7684)
        self.assertEqual(rows[1].tokens, 798500)
        self.assertEqual(rows[1].models, {"gpt-5.4": 0.0})
        self.assertEqual(rows[1].source, "codex")

    def test_period_shape_and_bad_rows(self):
        rows, warns = ccusage.parse_daily(fixture("ccusage_period_daily.json"), "mac", "gemini")
        self.assertEqual([r.date for r in rows], ["2026-12-18", "2026-12-19"])
        self.assertEqual(rows[0].tokens, 100)          # summed from parts when totalTokens is missing
        self.assertEqual(rows[0].models, {"gemini-3-pro": 0.0})
        self.assertEqual(rows[1].sessions, 3)
        self.assertEqual(len(warns), 1)                # "2026-12" is a month, not a day

    def test_empty(self):
        self.assertEqual(ccusage.parse_daily("", "a", "x"), ([], []))
        self.assertEqual(ccusage.parse_daily('{"daily": [], "totals": {}}', "a", "x"), ([], []))


class ClaudeCodeTest(unittest.TestCase):
    def dev(self, **opts):
        c = cfg([{"id": "pi", "sources": [{"type": "claude_code", **opts}]}])
        d = c.devices[0]
        return sources.make(d, d.sources[0], c)

    def test_local_run_uses_timeout_and_env(self):
        src = self.dev(dir="~/x", timeout_s=42)
        with mock.patch("subprocess.run", return_value=done(fixture("ccusage_claude_daily.json"))) as m:
            rows, warns = src.collect("2026-12-18")
        cmd = m.call_args.args[0]
        self.assertEqual(cmd[-9:], ["claude", "daily", "--json", "--offline", "--breakdown",
                                    "--timezone", "America/New_York", "--since", "20261218"])
        self.assertEqual(m.call_args.kwargs["timeout"], 42.0)
        self.assertTrue(m.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"].endswith("/x"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].device, "pi")

    def test_ssh_ccusage_runs_remotely(self):
        src = self.dev(ssh_ccusage={"host": "user@pi.local", "key": "/k/id", "dir": "~/.claude", "timeout_s": 77})
        with mock.patch("subprocess.run", return_value=done(fixture("ccusage_claude_daily.json"))) as m:
            rows, warns = src.collect("2026-12-18")
        self.assertEqual(m.call_count, 1)                       # no rsync
        cmd = m.call_args.args[0]
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[cmd.index("-i") + 1], "/k/id")
        self.assertEqual(cmd[-2], "user@pi.local")
        outer = shlex.split(cmd[-1])
        self.assertEqual(outer[:2], ["sh", "-lc"])
        inner = outer[2]
        self.assertIn(f"npx -y ccusage@{ccusage.CCUSAGE_VERSION} claude daily --json --offline --breakdown", inner)
        self.assertIn("--timezone America/New_York --since 20261218", inner)
        self.assertIn('CLAUDE_CONFIG_DIR="$HOME"/.claude', inner)
        self.assertEqual(m.call_args.kwargs["timeout"], 77.0)
        self.assertEqual(sum(r.cost_usd for r in rows), 7.1235)

    def test_ssh_ccusage_remote_cmd_no_login_shell(self):
        src = self.dev(ssh_ccusage={"host": "pi", "remote_cmd": "node /opt/ccusage/index.js", "login_shell": False,
                                    "port": 2222})
        with mock.patch("subprocess.run", return_value=done("")) as m:
            self.assertEqual(src.collect("2026-12-18"), ([], []))
        cmd = m.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-p") + 1], "2222")
        self.assertTrue(cmd[-1].startswith("node /opt/ccusage/index.js claude daily"))

    def test_ssh_failure_raises(self):
        src = self.dev(ssh_ccusage={"host": "pi"})
        with mock.patch("subprocess.run", return_value=done(rc=255, stderr="ssh: connect timed out")):
            with self.assertRaisesRegex(RuntimeError, "ssh exited 255"):
                src.collect("2026-12-18")

    def test_sync_and_ssh_are_exclusive(self):
        src = self.dev(ssh_ccusage={"host": "pi"}, sync={"host": "pi"})
        with self.assertRaises(ValueError):
            src.collect("2026-12-18")

    def test_sync_timeout_option(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            src = self.dev(dir=tmp, sync={"host": "pi", "timeout_s": 33})
            with mock.patch("subprocess.run", side_effect=[done(), done("")]) as m:
                src.collect("2026-12-18")
            self.assertEqual(m.call_args_list[0].args[0][0], "rsync")
            self.assertEqual(m.call_args_list[0].kwargs["timeout"], 33.0)


class CcusageAgentTest(unittest.TestCase):
    def make(self, **opts):
        c = cfg([{"id": "mac", "sources": [{"type": "ccusage_agent", **opts}]}])
        d = c.devices[0]
        return sources.make(d, d.sources[0], c)

    def test_registered(self):
        self.assertIs(sources.SOURCES["ccusage_agent"], CcusageAgentSource)

    def test_codex(self):
        src = self.make(agent="codex", env={"CODEX_HOME": "~/codex-home"}, timeout_s=9)
        with mock.patch("subprocess.run", return_value=done(fixture("ccusage_codex_daily.json"))) as m:
            rows, warns = src.collect("2026-12-01")
        cmd = m.call_args.args[0]
        self.assertEqual(cmd[-8:], ["codex", "daily", "--json", "--offline", "--timezone", "America/New_York",
                                    "--since", "20261201"])
        self.assertNotIn("--breakdown", cmd)
        env = m.call_args.kwargs["env"]
        self.assertEqual(env["CODEX_HOME"], os.path.expanduser("~/codex-home"))
        self.assertEqual(m.call_args.kwargs["timeout"], 9.0)
        self.assertEqual({r.source for r in rows}, {"codex"})
        self.assertEqual(round(sum(r.cost_usd for r in rows), 4), 0.8821)

    def test_name_override_and_remote(self):
        src = self.make(agent="opencode", name="opencode-pi", ssh_ccusage={"host": "pi", "env": {"X": "1"}})
        with mock.patch("subprocess.run", return_value=done(fixture("ccusage_codex_daily.json"))) as m:
            rows, _ = src.collect("2026-12-01")
        self.assertEqual(m.call_args.args[0][0], "ssh")
        self.assertIn("X=1 npx -y ccusage@", shlex.split(m.call_args.args[0][-1])[2])
        self.assertEqual({r.source for r in rows}, {"opencode-pi"})

    def test_requires_valid_agent(self):
        for bad in [{}, {"agent": ""}, {"agent": "codex; rm -rf /"}, {"agent": "claude"}]:
            with self.assertRaises(ValueError):
                self.make(**bad)

    def test_poller_stores_rows(self):
        c = cfg([{"id": "mac", "sources": [{"type": "ccusage_agent", "agent": "codex"}]}])
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        with mock.patch("subprocess.run", return_value=done(fixture("ccusage_codex_daily.json"))):
            warns = poller.collect_devices(c, conn, "2026-12-01")
        self.assertEqual(warns, [])
        self.assertEqual(round(db.usage_by_device_since(conn, "2026-12-01")["mac"], 4), 0.8821)


class HostValidationTest(unittest.TestCase):
    def test_rejects_option_like_hosts(self):
        from usage_poller.sources.ccusage import check_host, ssh_command
        for bad in ["-oProxyCommand=touch /tmp/x", "", "a b"]:
            with self.assertRaises(ValueError):
                check_host(bad)
        with self.assertRaises(ValueError):
            ssh_command({"host": "-oProxyCommand=x"}, ["claude", "daily"])
        self.assertEqual(check_host("user@pi.local"), "user@pi.local")


if __name__ == "__main__":
    unittest.main()
