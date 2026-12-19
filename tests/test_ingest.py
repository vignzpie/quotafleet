"""ingest.apply_payload: every field of a push is untrusted."""
import datetime as dt
import unittest

from usage_poller import config, db, ingest

NOW = dt.datetime(2026, 12, 19, 12, 0, tzinfo=dt.timezone.utc)


def cfg(**hub):
    return config.load(data={
        "hub": {"db": ":memory:", "timezone": "UTC", "ingest_token": "t", **hub},
        "accounts": [{"id": "default", "source": "none"}],
        "devices": [{"id": "laptop", "name": "Laptop", "sources": []},
                    {"id": "work-laptop", "name": "Work laptop", "remote": True, "sources": []}]})


def payload(dev="pi", rows=None, wins=None, **devkw):
    return {"version": 1, "device": {"id": dev, "name": devkw.get("name", "Pi"), "meta": devkw.get("meta", {})},
            "usage_daily": rows if rows is not None else [
                {"source": "claude_code", "date": "2026-12-18", "cost_usd": 3.5, "tokens": 10, "sessions": 1,
                 "models": {"claude-opus": 3.5}}],
            "account_windows": wins or []}


def win(**kw):
    w = {"ts": "2026-12-19T11:00:00+00:00", "window": "week", "used_pct": 40.0,
         "resets_at": "2026-12-22T19:00:00+00:00", "account": "default"}
    w.update(kw)
    return w


class ApplyPayloadTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = cfg()

    def apply(self, p, c=None, **kw):
        return ingest.apply_payload(self.conn, p, c or self.cfg, now=NOW, **kw)

    def test_ok_and_forced_device(self):
        p = payload(rows=[{"device": "laptop", "source": "codex", "date": "2026-12-18", "cost_usd": 1}])
        self.assertEqual(self.apply(p)["usage_rows"], 1)
        rows = db.usage_daily(self.conn)
        self.assertEqual([(r["device"], r["source"]) for r in rows], [("pi", "codex")])

    def test_bad_numbers(self):
        for bad in [float("nan"), float("inf"), -1, 1e12, "3.5", True, None, [1]]:
            p = payload(rows=[{"source": "s", "date": "2026-12-18", "cost_usd": bad}])
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.apply(p)
        for field, bad in [("tokens", -5), ("tokens", 10 ** 20), ("tokens", 1.5), ("sessions", "2"),
                           ("models", {"m": float("nan")}), ("models", {"m": -1}), ("models", ["x"])]:
            p = payload(rows=[{"source": "s", "date": "2026-12-18", "cost_usd": 1, field: bad}])
            with self.assertRaises(ValueError, msg=f"{field}={bad!r}"):
                self.apply(p)
        self.assertEqual(db.usage_daily(self.conn), [])  # nothing written on rejection
        self.assertEqual(db.devices(self.conn), [])

    def test_bad_dates_and_strings(self):
        for date in ["yesterday", "1970-01-01", "2999-01-01", "2026-12-25", "2026-13-01", 20261218, "2026-12-18T00"]:
            with self.assertRaises(ValueError, msg=repr(date)):
                self.apply(payload(rows=[{"source": "s", "date": date, "cost_usd": 1}]))
        for src in [None, 5, "", "x" * 65, "bad\nsource"]:
            with self.assertRaises(ValueError, msg=repr(src)):
                self.apply(payload(rows=[{"source": src, "date": "2026-12-18", "cost_usd": 1}]))
        for dev in [["pi"], {"a": 1}, 7, "", "../x", "a b", "x" * 65, "<script>"]:
            with self.assertRaises(ValueError, msg=repr(dev)):
                self.apply(payload(dev=dev))
        with self.assertRaises(ValueError):
            self.apply(payload(name="n" * 101))
        with self.assertRaises(ValueError):
            self.apply({"version": True, "device": {"id": "pi"}})

    def test_markup_in_names_is_stored_as_text(self):
        # Escaping is the dashboard's job (textContent); the hub keeps the string verbatim.
        p = payload(name="<img src=x onerror=alert(1)>",
                    rows=[{"source": "<b>s</b>", "date": "2026-12-18", "cost_usd": 1, "models": {"<svg>": 1}}])
        self.apply(p)
        self.assertEqual(db.devices(self.conn)[0]["name"], "<img src=x onerror=alert(1)>")

    def test_row_limits(self):
        rows = [{"source": f"s{i}", "date": "2026-12-18", "cost_usd": 1} for i in range(ingest.MAX_USAGE_ROWS + 1)]
        with self.assertRaisesRegex(ValueError, "too many"):
            self.apply(payload(rows=rows))
        with self.assertRaisesRegex(ValueError, "too many"):
            self.apply(payload(wins=[win()] * (ingest.MAX_WINDOWS + 1)), cfg(accept_account_windows=True))
        models = {f"m{i}": 1 for i in range(ingest.MAX_MODELS + 1)}
        with self.assertRaises(ValueError):
            self.apply(payload(rows=[{"source": "s", "date": "2026-12-18", "cost_usd": 1, "models": models}]))

    def test_oversized_meta_dropped(self):
        self.apply(payload(meta={"x": "y" * 10_000}))
        self.assertEqual(db.devices(self.conn)[0]["meta"], {})

    def test_max_devices(self):
        c = cfg(max_devices=2)
        self.apply(payload("a"), c)
        self.apply(payload("b"), c)
        with self.assertRaises(ingest.Rejected):
            self.apply(payload("c"), c)
        self.apply(payload("a"), c)            # existing devices still push
        self.apply(payload("work-laptop"), c)  # configured remote devices never count against the cap
        self.assertEqual(ingest.max_devices(cfg()), 50)

    def test_cannot_take_over_collected_device(self):
        with self.assertRaises(ingest.Rejected):
            self.apply(payload("laptop"))          # [[devices]] without remote = true
        db.upsert_device(self.conn, "desktop", "Desktop", "collected")
        with self.assertRaises(ingest.Rejected):
            self.apply(payload("desktop"))         # collected by the hub, known from the DB
        self.assertEqual(db.devices(self.conn)[0]["kind"], "collected")
        self.apply(payload("work-laptop"))       # remote = true: allowed

    def test_device_token_binding(self):
        with self.assertRaises(ingest.Rejected):
            self.apply(payload("pi"), bound_device="work-laptop")
        self.apply(payload("work-laptop"), bound_device="work-laptop")

    def test_account_windows_need_hub_opt_in(self):
        r = self.apply(payload(wins=[win()]))
        self.assertEqual(r["account_windows"], 0)
        self.assertEqual(r["account_windows_ignored"], 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM account_windows").fetchone()[0], 0)
        c = cfg(accept_account_windows=True)
        self.assertEqual(self.apply(payload(wins=[win()]), c)["account_windows"], 1)
        with self.assertRaises(ingest.Rejected):
            self.apply(payload(wins=[win(account="someone-else")]), c)
        for bad in [win(used_pct=float("nan")), win(used_pct=-1), win(used_pct="40"), win(ts="2999-01-01T00:00:00Z"),
                    win(ts="never"), win(window="<b>"), win(resets_at="2999-01-01T00:00:00Z")]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.apply(payload(wins=[bad]), c)


if __name__ == "__main__":
    unittest.main()
