import contextlib
import io
import os
import plistlib
import sys
import tempfile
import unittest
from unittest import mock

from usage_poller import cli, config, service


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        mock.patch.dict(os.environ, {"HOME": self.home, "XDG_CONFIG_HOME": ""}).start()
        # Any real launchctl/systemctl call would fail the test.
        self.run = mock.patch.object(service, "_run", side_effect=AssertionError("ran a real command")).start()
        self.cfg_path = os.path.join(self.home, "conf", "config.toml")
        os.makedirs(os.path.dirname(self.cfg_path))
        with open(self.cfg_path, "w") as f:
            f.write('[hub]\ndb = ":memory:"\n[account]\nsource = "none"\n')
        self.cfg = config.load(self.cfg_path)

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def plist_from(self, out):
        start = out.index("<?xml")
        end = out.index("</plist>") + len("</plist>")
        return plistlib.loads(out[start:end].encode())

    def test_launchd_poll(self):
        out = service.install(self.cfg, "poll", 600, dry_run=True, platform="darwin")
        p = self.plist_from(out)
        self.assertEqual(p["Label"], "io.github.usage-poller.poll")
        self.assertEqual(p["ProgramArguments"],
                         [sys.executable, "-m", "usage_poller", "--config", self.cfg_path, "poll"])
        self.assertEqual(p["StartInterval"], 600)
        self.assertNotIn("KeepAlive", p)
        self.assertEqual(p["StandardOutPath"], os.path.join(self.home, ".local/state/usage-poller/poll.log"))
        self.assertIn(os.path.dirname(sys.executable), p["EnvironmentVariables"]["PATH"].split(":"))
        self.assertIn(os.path.join(self.home, "Library/LaunchAgents/io.github.usage-poller.poll.plist"), out)
        self.assertIn(f"launchctl bootstrap gui/{os.getuid()}", out)
        self.assertIn(f"launchctl bootout gui/{os.getuid()}/io.github.usage-poller.poll", out)
        self.assertNotIn("local.usage-poller", out)
        self.assertFalse(os.path.exists(os.path.join(self.home, "Library")))  # dry run writes nothing

    def test_launchd_serve_keepalive(self):
        p = self.plist_from(service.install(self.cfg, "serve", dry_run=True, platform="darwin"))
        self.assertTrue(p["KeepAlive"])
        self.assertNotIn("StartInterval", p)
        self.assertEqual(p["ProgramArguments"][-1], "serve")

    def test_path_includes_tool_dirs(self):
        fake = {"node": "/opt/n/bin/node", "npx": "/opt/n/bin/npx", "hermes": "/opt/h/bin/hermes"}
        with mock.patch("shutil.which", side_effect=fake.get):
            p = self.plist_from(service.install(self.cfg, "push", dry_run=True, platform="darwin"))
        path = p["EnvironmentVariables"]["PATH"].split(":")
        self.assertEqual(path[:2], ["/opt/n/bin", "/opt/h/bin"])
        self.assertIn("/usr/bin", path)
        self.assertEqual(len(path), len(set(path)))

    def test_systemd_timer(self):
        out = service.install(self.cfg, "push", 900, dry_run=True, platform="linux")
        unit_dir = os.path.join(self.home, ".config/systemd/user")
        self.assertIn(f"# would write {unit_dir}/usage-poller-push.service", out)
        self.assertIn(f"# would write {unit_dir}/usage-poller-push.timer", out)
        self.assertIn("Type=oneshot", out)
        self.assertIn("OnUnitActiveSec=900s", out)
        self.assertIn(f"--config {self.cfg_path} push", out)
        self.assertIn("systemctl --user daemon-reload", out)
        self.assertIn("systemctl --user enable --now usage-poller-push.timer", out)
        self.assertNotIn("Restart=always", out)
        self.assertFalse(os.path.exists(unit_dir))

    def test_systemd_serve_service_only(self):
        units = service.systemd_units(self.cfg, "serve")
        self.assertEqual(list(units), ["usage-poller-serve.service"])
        self.assertIn("Restart=always", units["usage-poller-serve.service"])
        self.assertIn("WantedBy=default.target", units["usage-poller-serve.service"])
        out = service.install(self.cfg, "serve", dry_run=True, platform="linux")
        self.assertIn("enable --now usage-poller-serve.service", out)

    def test_uninstall_dry_run(self):
        out = service.uninstall(self.cfg, "poll", dry_run=True, platform="darwin")
        self.assertIn("launchctl bootout", out)
        self.assertIn("io.github.usage-poller.poll.plist", out)
        out = service.uninstall(self.cfg, "poll", dry_run=True, platform="linux")
        self.assertIn("disable --now usage-poller-poll.timer", out)

    def test_systemd_quoting(self):
        self.assertEqual(service._q("/a b/%h$x"), '"/a b/%%h$$x"')
        self.assertEqual(service._q("/usr/bin/python3"), "/usr/bin/python3")

    def test_validation(self):
        with self.assertRaises(ValueError):
            service.install(self.cfg, "nope", dry_run=True, platform="darwin")
        with self.assertRaises(ValueError):
            service.install(self.cfg, "poll", 5, dry_run=True, platform="darwin")
        with self.assertRaises(RuntimeError):
            service.install(self.cfg, "poll", dry_run=True, platform="win32")
        cfg = config.load(data={"account": {"source": "none"}})
        with self.assertRaises(ValueError):   # no config file -> nothing to point the job at
            service.install(cfg, "poll", dry_run=True, platform="darwin")

    def test_real_install_launchd_with_mocked_launchctl(self):
        calls = []

        def fake_run(cmd, check=True):
            calls.append(cmd)
            return mock.Mock(returncode=0 if cmd[1] != "print" else 113, stderr="")
        self.run.side_effect = fake_run
        service.install(self.cfg, "poll", platform="darwin")
        path = os.path.join(self.home, "Library/LaunchAgents/io.github.usage-poller.poll.plist")
        self.assertTrue(os.path.exists(path))
        self.assertEqual([c[1] for c in calls], ["print", "bootstrap"])   # not loaded -> no bootout
        calls.clear()
        self.run.side_effect = lambda cmd, check=True: calls.append(cmd) or mock.Mock(returncode=0, stderr="")
        service.install(self.cfg, "poll", platform="darwin")
        self.assertEqual([c[1] for c in calls], ["print", "bootout", "bootstrap"])
        service.uninstall(self.cfg, "poll", platform="darwin")
        self.assertFalse(os.path.exists(path))

    def test_cli_dry_run_flag(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["--config", self.cfg_path, "install", "poll", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("usage-poller", buf.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--config", self.cfg_path, "uninstall", "serve", "--dry-run"]), 0)


if __name__ == "__main__":
    unittest.main()
