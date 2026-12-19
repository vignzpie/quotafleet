import contextlib
import io
import os
import stat
import tempfile
import tomllib
import unittest
from unittest import mock

from usage_poller import cli, config, setup


class InitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        mock.patch.dict(os.environ, {"HOME": self.home}).start()
        self.which = mock.patch("shutil.which", return_value=None).start()
        self.out = []
        self.path = os.path.join(self.home, ".config/usage-poller/config.toml")

    def tearDown(self):
        mock.patch.stopall()
        self.tmp.cleanup()

    def run_init(self, **kw):
        kw.setdefault("yes", True)
        return setup.init(out=self.out.append, **kw)

    def load(self, path=None):
        with open(path or self.path, "rb") as f:
            data = tomllib.load(f)
        return data, config.load(path or self.path)

    def test_defaults_detect_dirs(self):
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(os.path.join(self.home, ".hermes"))
        self.which.side_effect = lambda n: os.path.join(self.home, ".local/bin/hermes") if n == "hermes" else None
        self.assertEqual(self.run_init(), 0)
        data, cfg = self.load()
        self.assertEqual([s.type for s in cfg.devices[0].sources], ["claude_code", "hermes"])
        self.assertEqual(cfg.accounts[0].source, "hermes")
        self.assertEqual(data["account"]["hermes_bin"], "~/.local/bin/hermes")
        self.assertIsNone(cfg.ingest_token)
        self.assertNotIn("agent", data)
        self.assertTrue(any("Next steps" in o for o in self.out))

    def test_nothing_found(self):
        self.assertEqual(self.run_init(), 0)
        _, cfg = self.load()
        self.assertEqual(cfg.devices[0].sources, [])
        self.assertEqual(cfg.accounts[0].source, "none")

    def test_codex_only_when_supported(self):
        os.makedirs(os.path.join(self.home, ".codex"))
        with mock.patch.object(setup, "detect", return_value={"codex": True, "codex_supported": False}):
            self.run_init()
        self.assertEqual(self.load()[1].devices[0].sources, [])
        with mock.patch.object(setup, "detect", return_value={"codex": True, "codex_supported": True}):
            self.run_init(force=True)
        with open(self.path) as f:
            text = f.read()
        self.assertIn('type = "ccusage_agent"', text)
        self.assertIn('agent = "codex"', text)

    def test_never_overwrites_without_force(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("# mine\n")
        self.assertEqual(self.run_init(), 1)
        with open(self.path) as f:
            self.assertEqual(f.read(), "# mine\n")
        self.assertEqual(self.run_init(force=True), 0)
        self.load()

    def test_hub_generates_token_private_file(self):
        self.run_init(hub=True)
        _, cfg = self.load()
        self.assertGreaterEqual(len(cfg.ingest_token), 32)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.run_init(hub=True, force=True)
        self.assertNotEqual(self.load()[1].ingest_token, cfg.ingest_token)

    def test_agent_mode(self):
        p = os.path.join(self.home, "elsewhere.toml")
        self.run_init(path=p, agent_url="http://hub.local:8787")
        data, cfg = self.load(p)
        self.assertEqual(cfg.hub_url, "http://hub.local:8787")
        self.assertEqual(cfg.this_device, cfg.devices[0].id)
        self.assertTrue(cfg.devices[0].remote)
        self.assertIsNone(cfg.ingest_token)       # agent configs get no generated token
        self.assertEqual(cfg.accounts[0].source, "none")
        self.assertEqual(data["agent"]["days"], 35)

    def test_interactive_answers(self):
        answers = iter(["my-box", "My Box", "UTC", "1500"])
        rc = setup.init(ask=lambda prompt: next(answers), out=self.out.append)
        self.assertEqual(rc, 0)
        _, cfg = self.load()
        self.assertEqual((cfg.devices[0].id, cfg.devices[0].name, cfg.timezone, cfg.limit_usd),
                         ("my-box", "My Box", "UTC", 1500.0))

    def test_interactive_blank_keeps_defaults_and_rejects_bad_tz(self):
        answers = iter(["", "", "Not/AZone", ""])
        self.assertEqual(setup.init(ask=lambda p: next(answers), out=self.out.append), 2)
        self.assertFalse(os.path.exists(self.path))

    def test_cli(self):
        p = os.path.join(self.home, "c.toml")
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(cli.main(["init", "--path", p, "--yes", "--hub"]), 0)
            self.assertEqual(cli.main(["init", "--path", p, "--yes"]), 1)
        self.assertIn("--config", buf.getvalue())
        self.assertIsNotNone(config.load(p).ingest_token)


if __name__ == "__main__":
    unittest.main()
