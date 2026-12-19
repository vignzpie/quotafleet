import email.message
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from unittest import mock

from usage_poller import account, config, db, poller
from usage_poller.config import AccountCfg

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
FAKE_TOKEN = "sk-ant-oat01-FAKE-test-token-not-real"
NOW = 1_800_000_000.0  # fixed clock


def fixture(name):
    with open(os.path.join(FIX, name)) as f:
        return f.read()


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def http_error(code, headers=None):
    h = email.message.Message()
    for k, v in (headers or {}).items():
        h[k] = v
    return urllib.error.HTTPError(account.USAGE_URL, code, "err", h, io.BytesIO(b"{}"))


class HermesTest(unittest.TestCase):
    def test_windows_and_details(self):
        with mock.patch("usage_poller.account.run", return_value=fixture("hermes_usage.json")):
            wins = account.fetch(AccountCfg(source="hermes"))
        self.assertEqual([w.window for w in wins], ["week", "week_fable"])
        self.assertEqual(wins[0].used_pct, 93.0)
        raw = wins[0].raw
        self.assertEqual(raw["surfaces"], {"Claude Code": 99, "Chats": 1, "Cowork": 0, "Other": 0})
        self.assertEqual(raw["extra_usage"]["is_enabled"], False)
        self.assertEqual(raw["credits_spent"], 0.0)
        self.assertEqual(raw["credits_currency"], "USD")
        self.assertEqual(raw["label"], "Current week")
        self.assertEqual(len(raw["details"]), 3)

    def test_extra_usage_enabled_variants(self):
        p = account.parse_hermes_details(["Extra usage: on, 12.50 / 1,000.00 USD (1.25%)",
                                          "This week by surface: Claude Code 97.5%, Chats 2.5%", "garbage", 7])
        self.assertEqual(p["extra_usage"]["is_enabled"], True)
        self.assertEqual(p["extra_usage"]["used_credits"], 12.5)
        self.assertEqual(p["extra_usage"]["monthly_limit"], 1000.0)
        self.assertEqual(p["extra_usage"]["utilization"], 1.25)
        self.assertEqual(p["surfaces"], {"Claude Code": 97.5, "Chats": 2.5})

    def test_unavailable(self):
        with mock.patch("usage_poller.account.run", return_value=json.dumps({"unavailable_reason": "logged out"})):
            with self.assertRaisesRegex(RuntimeError, "logged out"):
                account.fetch(AccountCfg(source="hermes"))


class OauthParseTest(unittest.TestCase):
    def test_mapping(self):
        wins = account.parse_oauth_usage(json.loads(fixture("oauth_usage.json")), "t", "acc")
        by = {w.window: w for w in wins}
        self.assertEqual(set(by), {"five_hour", "week", "week_opus", "week_fable", "extra_usage"})
        self.assertEqual(by["week"].used_pct, 93.0)
        self.assertEqual(by["week"].resets_at, "2026-12-23T19:00:00+00:00")
        self.assertEqual(by["week_opus"].used_pct, 41.5)
        self.assertIsNone(by["week_fable"].resets_at)
        ex = by["extra_usage"]
        self.assertEqual(ex.used_pct, 24.68)
        self.assertEqual(ex.raw["monthly_limit"], 5000)
        self.assertTrue(ex.raw["is_enabled"])
        self.assertTrue(all(w.account == "acc" and w.raw["cached"] is False for w in wins))

    def test_extra_usage_disabled_and_odd_values(self):
        wins = account.parse_oauth_usage({"extra_usage": {"is_enabled": False, "utilization": None},
                                          "seven_day": {"utilization": None}, "five_hour": "x"}, "t")
        self.assertEqual([(w.window, w.used_pct) for w in wins], [("extra_usage", 0.0)])


class ReadTokenTest(unittest.TestCase):
    def test_credentials_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "creds.json")
            with open(p, "w") as f:
                json.dump({"claudeAiOauth": {"accessToken": FAKE_TOKEN, "expiresAt": 123}}, f)
            self.assertEqual(account.read_token({"credentials_file": p}), (FAKE_TOKEN, 123.0))

    def test_keychain(self):
        out = json.dumps({"claudeAiOauth": {"accessToken": FAKE_TOKEN}})
        with mock.patch("sys.platform", "darwin"), \
                mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, out, "")) as m:
            self.assertEqual(account.read_token({}), (FAKE_TOKEN, None))
        self.assertEqual(m.call_args.args[0],
                         ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"])

    def test_missing_everything(self):
        with mock.patch("sys.platform", "linux"), mock.patch("os.path.exists", return_value=False):
            with self.assertRaisesRegex(account.AuthError, "sign in"):
                account.read_token({})

    def test_bad_json_does_not_echo(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "creds.json")
            with open(p, "w") as f:
                f.write(FAKE_TOKEN)
            with self.assertRaises(account.AuthError) as cm:
                account.read_token({"credentials_file": p})
            self.assertNotIn(FAKE_TOKEN, str(cm.exception))


class OauthFetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = os.path.join(self.tmp.name, "usage.db.account-cache.json")
        self.acc = AccountCfg(id="default", source="oauth", options={})
        p = mock.patch("usage_poller.account.read_token", return_value=(FAKE_TOKEN, (NOW + 3600) * 1000))
        self.read_token = p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def urlopen_ok(self):
        return mock.patch("usage_poller.account._urlopen", return_value=FakeResp(fixture("oauth_usage.json").encode()))

    def test_success_request_and_cache(self):
        with self.urlopen_ok() as m:
            wins = account.fetch_oauth(self.acc, self.cache, now=NOW)
        req = m.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.anthropic.com/api/oauth/usage")
        self.assertEqual(req.get_header("Anthropic-beta"), "oauth-2025-04-20")
        self.assertTrue(req.get_header("User-agent").startswith("usage-poller/"))
        self.assertIsNone(req.get_header("Authorization"))   # stripped after the call
        self.assertIn("week", {w.window for w in wins})
        with open(self.cache) as f:
            text = f.read()
        self.assertNotIn(FAKE_TOKEN, text)
        self.assertEqual(json.loads(text)["default"]["fetched_at"], NOW)
        self.assertEqual(os.stat(self.cache).st_mode & 0o777, 0o600)

    def test_sends_bearer(self):
        seen = {}

        def fake(req, timeout):
            seen["auth"] = req.get_header("Authorization")
            return FakeResp(b"{}")
        with mock.patch("usage_poller.account._urlopen", side_effect=fake):
            account.fetch_oauth(self.acc, self.cache, now=NOW)
        self.assertEqual(seen["auth"], "Bearer " + FAKE_TOKEN)

    def test_serves_cache_within_min_interval(self):
        with self.urlopen_ok():
            account.fetch_oauth(self.acc, self.cache, now=NOW)
        with mock.patch("usage_poller.account._urlopen") as m:
            wins = account.fetch_oauth(self.acc, self.cache, now=NOW + 60)
        m.assert_not_called()
        self.assertTrue(all(w.raw["cached"] for w in wins))
        self.assertEqual(wins[0].ts, "2027-01-15T08:00:00+00:00")  # original fetch time
        with self.urlopen_ok() as m:
            account.fetch_oauth(self.acc, self.cache, now=NOW + 121)
        m.assert_called_once()

    def test_429_with_cache_backs_off(self):
        with self.urlopen_ok():
            account.fetch_oauth(self.acc, self.cache, now=NOW)
        with mock.patch("usage_poller.account._urlopen", side_effect=http_error(429, {"Retry-After": "600"})):
            wins = account.fetch_oauth(self.acc, self.cache, now=NOW + 200)
        self.assertTrue(all(w.raw["cached"] and w.raw["stale"] for w in wins))
        with mock.patch("usage_poller.account._urlopen") as m:          # still backing off: no request
            wins = account.fetch_oauth(self.acc, self.cache, now=NOW + 500)
        m.assert_not_called()
        self.assertTrue(wins[0].raw["cached"])
        with self.urlopen_ok() as m:                              # backoff over
            account.fetch_oauth(self.acc, self.cache, now=NOW + 801)
        m.assert_called_once()

    def test_429_without_cache_raises(self):
        with mock.patch("usage_poller.account._urlopen", side_effect=http_error(429)):
            with self.assertRaisesRegex(RuntimeError, "429.*300s"):
                account.fetch_oauth(self.acc, self.cache, now=NOW)
        with mock.patch("usage_poller.account._urlopen") as m:
            with self.assertRaisesRegex(RuntimeError, "rate-limited"):
                account.fetch_oauth(self.acc, self.cache, now=NOW + 10)
        m.assert_not_called()

    def test_retry_after_http_date(self):
        self.assertEqual(account._retry_after("Thu, 01 Jan 1970 00:01:40 GMT", 40.0), 60.0)
        self.assertEqual(account._retry_after("nonsense", 0), account.DEFAULT_RETRY_AFTER_S)

    def test_retry_after_robust(self):
        ra = account._retry_after
        self.assertEqual(ra("120", 0), 120.0)
        self.assertEqual(ra("-5", 0), 0.0)
        self.assertEqual(ra("1e12", 0), account.MAX_RETRY_AFTER_S)
        for odd in ["nan", "inf", "-inf", "", "   ", None, 5, "Thu, 99 Foo 1970", "x" * 10_000]:
            self.assertEqual(ra(odd, 0), account.DEFAULT_RETRY_AFTER_S, repr(odd))
        self.assertEqual(ra("Thu, 01 Jan 1970 00:01:40 -0000", 40.0), 60.0)  # naive date = GMT, not local time

    def test_429_with_infinite_retry_after_does_not_crash(self):
        with mock.patch("usage_poller.account._urlopen", side_effect=http_error(429, {"Retry-After": "inf"})):
            with self.assertRaisesRegex(RuntimeError, "300s"):
                account.fetch_oauth(self.acc, self.cache, now=NOW)
        with open(self.cache, "w") as f:
            json.dump({"default": {"backoff_until": "garbage", "fetched_at": None}}, f)
        with self.urlopen_ok():
            self.assertTrue(account.fetch_oauth(self.acc, self.cache, now=NOW))

    def test_token_never_in_errors_cache_or_repr(self):
        errors = [http_error(500), http_error(401), http_error(302), http_error(429),
                  urllib.error.URLError("offline"), TimeoutError("timed out"), ConnectionResetError()]
        for err in errors:
            with mock.patch("usage_poller.account._urlopen", side_effect=err):
                with self.assertRaises(Exception) as cm:
                    account.fetch_oauth(self.acc, None, now=NOW)
            e = cm.exception
            self.assertNotIsInstance(e, (OSError, urllib.error.URLError), repr(err))
            for text in (str(e), repr(e), repr(e.__context__), repr(e.__cause__)):
                self.assertNotIn(FAKE_TOKEN, text)
            self.assertTrue(e.__suppress_context__)
        with self.urlopen_ok():
            account.fetch_oauth(self.acc, self.cache, now=NOW)
        with open(self.cache) as f:
            self.assertNotIn(FAKE_TOKEN, f.read())
        self.assertEqual(os.stat(self.cache).st_mode & 0o777, 0o600)

    def test_oauth_url_must_be_https(self):
        for url in ["http://api.example.com/usage", "ftp://x", "file:///etc/passwd"]:
            acc = AccountCfg(id="default", source="oauth", options={"url": url})
            with mock.patch("usage_poller.account._urlopen") as m:
                with self.assertRaises(account.AuthError):
                    account.fetch_oauth(acc, None, now=NOW)
            m.assert_not_called()

    def test_oauth_opener_refuses_redirects_and_verifies_tls(self):
        self.assertIsNone(account._NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere/"))
        https = [h for h in account._opener.handlers if isinstance(h, account.urllib.request.HTTPSHandler)]
        self.assertEqual(https[0]._context.verify_mode, account.ssl.CERT_REQUIRED)
        self.assertTrue(https[0]._context.check_hostname)

    def test_401_says_open_claude_code_and_never_refreshes(self):
        with mock.patch("usage_poller.account._urlopen", side_effect=http_error(401)) as m:
            with self.assertRaisesRegex(account.AuthError, "open Claude Code once") as cm:
                account.fetch_oauth(self.acc, self.cache, now=NOW)
        self.assertEqual(m.call_count, 1)
        self.assertNotIn(FAKE_TOKEN, str(cm.exception))

    def test_expired_token_no_request(self):
        self.read_token.return_value = (FAKE_TOKEN, (NOW - 1) * 1000)
        with mock.patch("usage_poller.account._urlopen") as m:
            with self.assertRaisesRegex(account.AuthError, "expired.*open Claude Code once"):
                account.fetch_oauth(self.acc, self.cache, now=NOW)
        m.assert_not_called()

    def test_other_errors(self):
        with mock.patch("usage_poller.account._urlopen", side_effect=http_error(500)):
            with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
                account.fetch_oauth(self.acc, self.cache, now=NOW)
        with mock.patch("usage_poller.account._urlopen", side_effect=urllib.error.URLError("offline")):
            with self.assertRaisesRegex(RuntimeError, "unreachable"):
                account.fetch_oauth(self.acc, self.cache, now=NOW)
        with mock.patch("usage_poller.account._urlopen", return_value=FakeResp(b"<html>")):
            with self.assertRaisesRegex(RuntimeError, "not JSON"):
                account.fetch_oauth(self.acc, self.cache, now=NOW)

    def test_cache_path(self):
        c = config.load(data={"hub": {"db": "/x/usage.db"}, "account": {"source": "oauth"}})
        self.assertEqual(account.cache_path(c.accounts[0], c), "/x/usage.db.account-cache.json")
        self.assertIsNone(account.cache_path(AccountCfg(source="oauth"), None))
        self.assertEqual(account.cache_path(AccountCfg(options={"cache_file": "/y/c.json"})), "/y/c.json")

    def test_poll_end_to_end(self):
        dbp = os.path.join(self.tmp.name, "usage.db")
        c = config.load(data={"hub": {"db": dbp, "limit_usd": 1000}, "account": {"source": "oauth"}, "devices": []})
        conn = db.connect(dbp)
        self.addCleanup(conn.close)
        with self.urlopen_ok():
            r = poller.poll(c, conn, collect=False)[0]
        self.assertEqual(r.account_pct, 93.0)
        self.assertTrue(os.path.exists(dbp + ".account-cache.json"))
        stored = conn.execute("SELECT group_concat(raw) FROM account_windows").fetchone()[0]
        self.assertNotIn(FAKE_TOKEN, stored)


if __name__ == "__main__":
    unittest.main()
