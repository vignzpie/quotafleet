import datetime as dt
import unittest
from unittest import mock

from usage_poller import analytics, config, db

try:
    from tests.helpers import RESET, T0, add_run, make_cfg, series
except ImportError:  # discovered with tests/ as top level
    from helpers import RESET, T0, add_run, make_cfg, series

H = dt.timedelta(hours=1)


class HelpersTest(unittest.TestCase):
    def test_percentile_and_theil_sen(self):
        self.assertEqual(analytics.percentile([5], 90), 5)
        self.assertAlmostEqual(analytics.percentile(list(range(11)), 90), 9.0)
        self.assertAlmostEqual(analytics.theil_sen([(0, 0), (1, 2), (2, 4), (3, 100), (4, 8), (5, 10)]), 2.0)

    def test_same_reset_tolerates_jitter(self):
        self.assertTrue(analytics.same_reset("2026-12-17T19:00:00+00:00", "2026-12-17T19:00:00.4Z"))
        self.assertFalse(analytics.same_reset("2026-12-17T19:00:00+00:00", "2026-12-24T19:00:00+00:00"))
        self.assertFalse(analytics.same_reset(None, "2026-12-17T19:00:00+00:00"))


class ForecastTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = make_cfg()

    def test_empty(self):
        self.assertEqual(analytics.forecast(self.conn, self.cfg), {})

    def test_steady_integer_steps(self):
        # true pace 2 pts/h, observed as whole points every 5 minutes for 8 hours
        pcts = [float(int(40 + 2 * i / 12)) for i in range(97)]
        last = series(self.conn, T0, 5, pcts)
        fc = analytics.forecast(self.conn, self.cfg, now=last)
        self.assertEqual(fc["method"], "window")
        self.assertAlmostEqual(fc["basis_hours"], 6.0)
        self.assertAlmostEqual(fc["pace_pct_per_hour"], 2.0, delta=0.2)
        # 56% at 20:00 UTC, 44 pts at 2/h -> ~22 h later, before the reset (Dec 17 19:00)
        hit = analytics.parse(fc["hits_100_at"])
        self.assertAlmostEqual((hit - last).total_seconds() / 3600, 22, delta=2.5)
        self.assertAlmostEqual(fc["hours_to_100"], 22, delta=2.5)
        self.assertGreater(fc["projected_pct_at_reset"], 100)

    def test_outlier_step_is_robust(self):
        pcts = [float(int(40 + i / 12)) for i in range(73)]   # 1 pt/h
        pcts[40] = 70.0                                       # one glitchy reading
        last = series(self.conn, T0, 5, pcts)
        fc = analytics.forecast(self.conn, self.cfg, now=last)
        self.assertLess(fc["pace_pct_per_hour"], 1.5)

    def test_flat_then_projection_below_100(self):
        last = series(self.conn, T0, 10, [30.0] * 40)
        fc = analytics.forecast(self.conn, self.cfg, now=last)
        self.assertEqual(fc["method"], "window")
        # 6 h flat at a whole number: true rise is at most 1 point
        self.assertLessEqual(fc["pace_pct_per_hour"], 1 / 6 + 1e-6)
        self.assertIsNone(fc["hits_100_at"])
        self.assertIsNone(fc["hours_to_100"])
        self.assertLess(fc["projected_pct_at_reset"], 100)

    def test_recent_burst_not_hidden_by_old_flat(self):
        pcts = [20.0] * 36 + [float(20 + i) for i in range(1, 13)]   # flat 6 h, then +12 in 2 h (5-min polls)
        last = series(self.conn, T0, 10, pcts)
        fc = analytics.forecast(self.conn, self.cfg, now=last)
        self.assertGreater(fc["pace_pct_per_hour"], 1.5)

    def test_configurable_window(self):
        pcts = [float(int(10 + i / 6)) for i in range(60)]   # 1 pt/h, 10-min polls, ~10 h
        last = series(self.conn, T0, 10, pcts)
        fc = analytics.forecast(self.conn, make_cfg(analytics={"forecast_hours": 3}), now=last)
        self.assertAlmostEqual(fc["basis_hours"], 3.0)

    def test_falls_back_to_week_average(self):
        # a single poll: 3.5 days into the week at 42% -> 0.5 pts/h
        t = RESET - dt.timedelta(days=3, hours=12)
        add_run(self.conn, t, 42.0)
        fc = analytics.forecast(self.conn, self.cfg, now=t)
        self.assertEqual(fc["method"], "week_average")
        self.assertAlmostEqual(fc["pace_pct_per_hour"], 0.5, places=3)
        self.assertAlmostEqual(fc["projected_pct_at_reset"], 84.0, places=1)
        self.assertIsNone(fc["hits_100_at"])

    def test_ignores_previous_week(self):
        old_reset = RESET - dt.timedelta(days=7)
        series(self.conn, old_reset - 10 * H, 10, [90.0 + i / 10 for i in range(50)], resets=old_reset)
        t = old_reset + 2 * H
        series(self.conn, t, 10, [1.0, 1.0, 2.0])
        fc = analytics.forecast(self.conn, self.cfg, now=t + H)
        self.assertEqual(fc["current_pct"], 2.0)
        self.assertEqual(fc["method"], "week_average")

    def test_already_over_100(self):
        last = series(self.conn, T0, 10, [99.0] * 10 + [100.0] * 10)
        fc = analytics.forecast(self.conn, self.cfg, now=last + H)
        self.assertEqual(fc["hours_to_100"], 0)
        self.assertEqual(fc["hits_100_at"], last.isoformat(timespec="seconds"))


    def test_blend_with_week_average_when_recent_data_is_thin(self):
        # 3.5 days into the week at 42% (week average 0.5 pts/h), then 1.5 h of polls with one step
        t = RESET - dt.timedelta(days=3, hours=12)
        last = series(self.conn, t, 10, [41.0] * 5 + [42.0] * 5)
        fc = analytics.forecast(self.conn, self.cfg, now=last)
        self.assertEqual(fc["method"], "blend")
        self.assertEqual(fc["recent_weight"], 0.25)                # max(1.5 h / 6 h, 1 step / 4)
        w, rec, avg = fc["recent_weight"], fc["recent_pace_pct_per_hour"], fc["week_avg_pace_pct_per_hour"]
        self.assertAlmostEqual(fc["pace_pct_per_hour"], w * rec + (1 - w) * avg, places=2)
        self.assertLess(fc["pace_pct_per_hour"], rec)

    def test_uncertainty_band(self):
        pcts = [float(int(40 + 2 * i / 12)) for i in range(97)]
        last = series(self.conn, T0, 5, pcts)
        fc = analytics.forecast(self.conn, self.cfg, now=last)
        for k in ("pace_pct_per_hour", "basis_hours", "method", "current_pct", "as_of", "resets_at",
                  "projected_pct_at_reset", "hits_100_at", "hours_to_100"):      # contract keys kept
            self.assertIn(k, fc)
        self.assertLessEqual(fc["pace_low_pct_per_hour"], fc["pace_pct_per_hour"])
        self.assertGreaterEqual(fc["pace_high_pct_per_hour"], fc["pace_pct_per_hour"])
        self.assertLess(fc["projected_low"], fc["projected_pct_at_reset"])
        self.assertGreaterEqual(fc["projected_high"], fc["projected_pct_at_reset"])
        # the low end is "back to the week average"
        to_reset = (RESET - last).total_seconds() / 3600
        self.assertAlmostEqual(fc["projected_low"], fc["current_pct"] + fc["week_avg_pace_pct_per_hour"] * to_reset,
                               delta=0.2)

    def test_step_midpoints_recover_true_pace(self):
        # 1.5 pts/h true pace, 25-minute polls not aligned with the steps, floor-quantized
        for phase in (0.0, 0.3, 0.7):
            conn = db.connect(":memory:")
            self.addCleanup(conn.close)
            pcts = [float(int(20 + phase + 1.5 * i * 25 / 60)) for i in range(15)]
            last = series(conn, T0, 25, pcts)
            fc = analytics.forecast(conn, self.cfg, now=last)
            self.assertEqual(fc["method"], "window")
            self.assertAlmostEqual(fc["pace_pct_per_hour"], 1.5, delta=0.12, msg=f"phase {phase}")


class CalibrateTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_stretches(self):
        runs = [{"ts": str(i), "resets_at": RESET.isoformat(), "account_pct": p, "local_usd": l}
                for i, (p, l) in enumerate([(10, 0), (11, 5), (13, 30), (13, 31), (16, 60), (20, 60)])]
        s = analytics.calibration_stretches(runs, 3)
        # 10->13 (+$30) and 13->16 (+$30); 16->20 has no local rise, so it is skipped
        self.assertEqual([x["implied_limit_usd"] for x in s], [1000.0, 1000.0])
        self.assertEqual([(x["from"], x["to"]) for x in s], [("0", "2"), ("2", "4")])

    def test_estimate_is_p90_and_stored(self):
        cfg = make_cfg(limit="auto")
        # 10 stretches of +4 pts; local $ per stretch: 20,24,...,56 -> implied 500..1400
        pct, local, t = 0.0, 0.0, T0
        add_run(self.conn, t, pct, local)
        for i in range(10):
            t += H; pct += 4; local += 20 + 4 * i
            add_run(self.conn, t, pct, local)
        cal = analytics.calibrate(self.conn, cfg, now=t)
        self.assertEqual(cal["n"], 10)
        self.assertAlmostEqual(cal["estimate_usd"], 1310.0, delta=1)
        self.assertAlmostEqual(cal["median_usd"], 950.0, delta=1)
        self.assertEqual(cal["confidence"], "high")          # 10 stretches that agree well enough
        self.assertTrue(cal["stored"])
        self.assertAlmostEqual(db.get_setting(self.conn, "calibrated_limit_usd"), 1310.0, delta=1)
        from usage_poller import poller
        self.assertAlmostEqual(poller.effective_limit(cfg, self.conn), 1310.0, delta=1)

    def test_few_stretches_not_stored(self):
        series(self.conn, T0, 60, [0, 4, 8], [0, 40, 80])
        cal = analytics.calibrate(self.conn, make_cfg(), now=T0 + 3 * H)
        self.assertEqual(cal["n"], 2)
        self.assertEqual(cal["confidence"], "low")
        self.assertFalse(cal["stored"])
        self.assertIsNone(db.get_setting(self.conn, "calibrated_limit_usd"))

    def test_no_store_flag_and_cross_week(self):
        # rises across a reset boundary must not count
        old = RESET - dt.timedelta(days=7)
        add_run(self.conn, old - H, 5.0, 100.0, resets=old)
        add_run(self.conn, old + H, 50.0, 0.0)
        self.assertEqual(analytics.calibrate(self.conn, make_cfg(), now=old + 2 * H), {})
        series(self.conn, old + 2 * H, 60, [50 + 4 * i for i in range(7)], [10 * i for i in range(7)])
        cal = analytics.calibrate(self.conn, make_cfg(), now=old + 10 * H, store=False)
        self.assertEqual(cal["n"], 6)
        self.assertFalse(cal["stored"])
        self.assertIsNone(db.get_setting(self.conn, "calibrated_limit_usd"))


    def stretches(self, start, n, usd_per_4pts, resets=RESET, pct0=0.0):
        """n + 1 hourly polls, +4 pts and +usd_per_4pts local $ each hour."""
        for i in range(n + 1):
            add_run(self.conn, start + i * H, pct0 + 4 * i, usd_per_4pts * i, resets=resets)
        return start + n * H

    def test_high_confidence_needs_ten_stretches(self):
        self.stretches(T0 - 20 * H, 9, 40)
        cal = analytics.calibrate(self.conn, make_cfg(), now=T0)
        self.assertEqual((cal["n"], cal["confidence"]), (9, "medium"))
        add_run(self.conn, T0 - 10 * H, 40.0, 400.0)
        cal = analytics.calibrate(self.conn, make_cfg(), now=T0)
        self.assertEqual((cal["n"], cal["confidence"]), (10, "high"))

    def test_whole_finished_week_counts(self):
        from usage_poller.models import UsageDay
        old = RESET - dt.timedelta(days=7)
        start = old - dt.timedelta(days=7)
        # polled from 1 h after the week start to 1 h before its reset; finished at 50%
        add_run(self.conn, start + H, 0.0, 0.0, resets=old)
        add_run(self.conn, old - H, 50.0, 500.0, resets=old)
        db.upsert_usage(self.conn, [UsageDay("laptop", "claude_code", "2026-12-05", 400.0),
                                    UsageDay("pi", "claude_code", "2026-12-08", 200.0),
                                    UsageDay("laptop", "claude_code", "2026-12-11", 99.0)])   # next week
        cal = analytics.calibrate(self.conn, make_cfg(), now=T0, store=False)
        # the first->last poll rise is an ordinary stretch ($500 / 50% = $1000); the whole week adds one
        self.assertEqual((cal["n_weeks"], cal["n_stretches"]), (1, 1))
        self.assertEqual(cal["lower_bound_usd"], 1200.0)                # $600 (usage_daily) / 50%
        self.assertEqual(cal["estimate_usd"], 1200.0)
        self.assertEqual(cal["flags"], ["raised_to_lower_bound"])
        # an unfinished week (last poll long before the reset) is not used
        self.conn.execute("DELETE FROM poll_runs WHERE ts = ?", ((old - H).isoformat(timespec="seconds"),))
        add_run(self.conn, old - 30 * H, 50.0, 500.0, resets=old)
        cal = analytics.calibrate(self.conn, make_cfg(), now=T0, store=False)
        self.assertEqual((cal["n_weeks"], cal["n_stretches"], cal["lower_bound_usd"]), (0, 1, None))

    def test_never_below_physical_lower_bound(self):
        from usage_poller.models import UsageDay
        cfg = make_cfg(limit="auto")
        old = RESET - dt.timedelta(days=7)
        add_run(self.conn, old - dt.timedelta(days=7) + H, 0.0, 0.0, resets=old)
        add_run(self.conn, old - H, 60.0, 0.0, resets=old)    # polls saw no local $ (collected later)
        db.upsert_usage(self.conn, [UsageDay("laptop", "claude_code", "2026-12-06", 720.0)])   # $720 / 60% = $1200
        self.stretches(T0, 8, 32)                                       # stretches imply only $800
        cal = analytics.calibrate(self.conn, cfg, now=T0 + 9 * H)
        self.assertLess(cal["p90_usd"], 1200.0)
        self.assertEqual(cal["estimate_usd"], 1200.0)
        self.assertEqual(cal["flags"], ["raised_to_lower_bound"])
        self.assertTrue(cal["stored"])
        self.assertEqual(db.get_setting(self.conn, "calibrated_limit_usd"), 1200.0)

    def test_implausibly_high_is_flagged_not_stored(self):
        cfg = make_cfg(limit="auto")                                    # default_limit_usd 1950
        self.stretches(T0, 6, 320)                                      # implies $8,000 > 3 x 1950
        cal = analytics.calibrate(self.conn, cfg, now=T0 + 7 * H)
        self.assertEqual(cal["estimate_usd"], 8000.0)
        self.assertIn("above_3x_default", cal["flags"])
        self.assertEqual(cal["confidence"], "low")
        self.assertFalse(cal["stored"])
        self.assertIsNone(db.get_setting(self.conn, "calibrated_limit_usd"))
        self.assertIn("above_3x_default", analytics.report_text(self.conn, cfg, now=T0 + 7 * H))


class AnomalyTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = make_cfg()

    def kinds(self, now):
        return [a["kind"] for a in analytics.detect_anomalies(self.conn, self.cfg, now=now)]

    def test_quiet(self):
        last = series(self.conn, T0, 10, [float(10 + i // 6) for i in range(30)], [i * 10.0 for i in range(30)])
        self.assertEqual(self.kinds(last), [])

    def test_early_reset_drop(self):
        series(self.conn, T0, 10, [80.0, 81.0, 5.0])
        self.assertEqual(self.kinds(T0 + H), ["early_reset"])

    def test_early_reset_resets_at_changed(self):
        add_run(self.conn, T0, 40.0)
        add_run(self.conn, T0 + 0.1 * H, 41.0, resets=T0 + dt.timedelta(days=7))
        an = analytics.detect_anomalies(self.conn, self.cfg, now=T0 + H)
        self.assertEqual([a["kind"] for a in an], ["early_reset"])
        self.assertIn("resets_at moved", an[0]["message"])

    def test_normal_reset_is_not_anomaly(self):
        add_run(self.conn, RESET - 0.1 * H, 95.0)
        add_run(self.conn, RESET + 0.1 * H, 0.0, resets=RESET + dt.timedelta(days=7))
        self.assertEqual(self.kinds(RESET + H), [])

    def test_drain_spike_once(self):
        # +12 pts in 50 min (implied $120 at $1000) while local rose only $5
        pcts = [20, 22, 24, 26, 28, 30, 32, 34, 36]
        last = series(self.conn, T0, 10, [float(p) for p in pcts], [i * 1.0 for i in range(9)])
        an = analytics.detect_anomalies(self.conn, self.cfg, now=last)
        self.assertEqual([a["kind"] for a in an], ["drain_spike"])
        self.assertIn("another device", an[0]["message"])

    def test_spike_explained_by_local_usage(self):
        last = series(self.conn, T0, 10, [20.0, 25.0, 32.0], [0.0, 50.0, 110.0])
        self.assertEqual(self.kinds(last), [])

    def test_stale_device(self):
        db.upsert_device(self.conn, "pi", "Pi", "collected", seen_at=(T0 - 3 * H).isoformat())
        db.upsert_device(self.conn, "mac", "Mac", "collected", seen_at=(T0 - 0.5 * H).isoformat())
        db.upsert_device(self.conn, "work", "Work", "pushed", seen_at=(T0 - 9 * H).isoformat())
        db.upsert_device(self.conn, "new", "New", "collected")
        an = analytics.detect_anomalies(self.conn, self.cfg, now=T0)
        self.assertEqual([(a["kind"], a["device"]) for a in an], [("stale_device", "pi")])

    def test_old_anomalies_outside_lookback(self):
        series(self.conn, T0, 10, [80.0, 5.0])
        self.assertEqual(self.kinds(T0 + 30 * H), [])


    def two_weeks(self, prev_usd, cur_usd, cur_n=12):
        """Previous week: 12 hourly +4 pt stretches ending at its reset; current week: cur_n from its start."""
        old = RESET - dt.timedelta(days=7)
        for i in range(13):
            add_run(self.conn, old - (13 - i) * H, 40.0 + 4 * i, prev_usd * i, resets=old)
        for i in range(cur_n + 1):
            add_run(self.conn, old + (i + 1) * H, 4.0 * i, cur_usd * i)
        return old + (cur_n + 2) * H

    def test_limit_changed(self):
        now = self.two_weeks(40, 26)          # $1000 -> $650 per 100%
        an = [a for a in analytics.detect_anomalies(self.conn, self.cfg, now=now) if a["kind"] == "limit_changed"]
        self.assertEqual(len(an), 1)
        self.assertEqual(an[0]["message"], "Your weekly limit looks ~35% lower than last week (~$650 vs ~$1,000)")
        self.assertEqual(an[0]["ts"], (RESET - dt.timedelta(days=7) + 11 * H).isoformat(timespec="seconds"))
        weekly = analytics.calibrate(self.conn, self.cfg, now=now, store=False)["weekly"]
        self.assertEqual([(w["estimate_usd"], w["confidence"]) for w in weekly], [(1000.0, "high"), (650.0, "high")])

    def test_limit_changed_needs_high_confidence_and_big_change(self):
        now = self.two_weeks(40, 26, cur_n=6)                          # only 6 stretches this week
        self.assertNotIn("limit_changed", self.kinds(now))

    def test_small_change_is_not_anomaly(self):
        now = self.two_weeks(40, 32)                                   # -20%
        self.assertNotIn("limit_changed", self.kinds(now))


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = make_cfg(alerts={"thresholds": [50, 75, 90], "notify": ["stdout"], "forecast_warn_hours": 24})
        self.p = mock.patch("usage_poller.alerts.send", return_value=[])
        self.send = self.p.start()
        self.addCleanup(self.p.stop)

    def test_threshold_once_per_week_and_highest_only(self):
        add_run(self.conn, T0, 10.0)
        self.assertEqual(analytics.check_alerts(self.conn, self.cfg, now=T0), [])
        add_run(self.conn, T0 + H, 80.0)
        msgs = analytics.check_alerts(self.conn, self.cfg, now=T0 + H)
        th = [m for m in msgs if "crossed" in m]
        self.assertEqual(len(th), 1)
        self.assertIn("crossed 75%", th[0])
        add_run(self.conn, T0 + 2 * H, 82.0)
        self.assertFalse([m for m in analytics.check_alerts(self.conn, self.cfg, now=T0 + 2 * H) if "crossed" in m])
        add_run(self.conn, T0 + 3 * H, 91.0)
        self.assertTrue(any("crossed 90%" in m for m in analytics.check_alerts(self.conn, self.cfg, now=T0 + 3 * H)))
        # next week: thresholds re-arm
        nxt = RESET + dt.timedelta(days=7)
        add_run(self.conn, RESET + H, 55.0, resets=nxt)
        msgs = analytics.check_alerts(self.conn, self.cfg, now=RESET + H)
        self.assertTrue(any("crossed 50%" in m for m in msgs))
        self.send.assert_called()
        self.assertEqual(self.send.call_args.args[0], ["stdout"])

    def test_forecast_warning_once(self):
        last = series(self.conn, T0, 10, [float(60 + i // 3) for i in range(40)])   # ~2 pts/h at 73%
        msgs = analytics.check_alerts(self.conn, self.cfg, now=last)
        self.assertEqual(len([m for m in msgs if "hit 100%" in m]), 1)
        add_run(self.conn, last + 0.1 * H, 74.0)
        msgs = analytics.check_alerts(self.conn, self.cfg, now=last + 0.1 * H)
        self.assertEqual([m for m in msgs if "hit 100%" in m], [])

    def test_anomaly_alert_once(self):
        series(self.conn, T0, 10, [40.0, 41.0, 3.0])
        db.upsert_device(self.conn, "pi", "Pi", "collected", seen_at=(T0 - 5 * H).isoformat())
        msgs = analytics.check_alerts(self.conn, self.cfg, now=T0 + H)
        self.assertTrue(any("reset early" in m for m in msgs))
        self.assertTrue(any("not collected" in m for m in msgs))
        self.assertEqual(analytics.check_alerts(self.conn, self.cfg, now=T0 + 1.5 * H), [])

    def test_accepts_pollrun_objects_and_logs(self):
        from usage_poller.models import PollRun
        run = PollRun(ts=T0.isoformat(), account="default", week_start=None, resets_at=RESET.isoformat(),
                      account_pct=95.0, local_usd=0, limit_usd=1000, local_pct=0, other_pct=95.0)
        db.insert_poll_run(self.conn, run)
        msgs = analytics.check_alerts(self.conn, self.cfg, [run], now=T0)
        self.assertTrue(any("crossed 90%" in m for m in msgs))
        st = analytics.status(self.conn, self.cfg, now=T0)
        self.assertTrue(any("crossed 90%" in a["message"] for a in st["alerts"]))
        # 50 and 75 were crossed at the same time: one message, no "(covered by ...)" placeholders
        sent = [c.args[1] for c in self.send.call_args_list]
        self.assertEqual(len([m for m in sent if "crossed" in m]), 1)
        self.assertFalse([a for a in st["alerts"] if "covered" in a["message"]])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM alerts WHERE kind='threshold'").fetchone()[0], 1)
        self.assertEqual(self.send.call_args_list[0].kwargs["pct"], 95.0)


    def test_limit_changed_alert_once(self):
        old = RESET - dt.timedelta(days=7)
        for i in range(13):
            add_run(self.conn, old - (13 - i) * H, 40.0 + 4 * i, 40.0 * i, resets=old)
        for i in range(13):
            add_run(self.conn, old + (i + 1) * H, 4.0 * i, 26.0 * i)
        now = old + 14 * H
        msgs = analytics.check_alerts(self.conn, self.cfg, now=now)
        self.assertEqual(len([m for m in msgs if "limit looks" in m]), 1)
        self.assertEqual([m for m in analytics.check_alerts(self.conn, self.cfg, now=now + 2 * H) if "limit looks" in m],
                         [])


class StatusWeeksReportTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = make_cfg(limit="auto")

    def test_status_shape_empty(self):
        st = analytics.status(self.conn, self.cfg, now=T0)
        self.assertEqual(set(st), {"account", "now", "latest", "snapshot", "limit_usd", "limit_source", "forecast",
                                   "calibration", "windows", "devices", "anomalies", "alerts", "headroom"})
        self.assertIsNone(st["latest"])
        self.assertEqual(st["limit_source"], "default")
        self.assertEqual(st["limit_usd"], 1950.0)
        self.assertEqual(analytics.report_text(self.conn, self.cfg), "No polls yet. Run: usage-poller poll")

    def test_status_full(self):
        from usage_poller.models import AccountWindow, UsageDay
        db.set_setting(self.conn, "calibrated_limit_usd", 1500)
        db.upsert_device(self.conn, "mac", "MacBook", "collected", seen_at=(T0 - 0.1 * H).isoformat())
        db.upsert_device(self.conn, "pi", "Pi", "collected", seen_at=(T0 - 1 * H).isoformat())
        db.upsert_usage(self.conn, [UsageDay("mac", "claude_code", "2026-12-13", 70.0),
                                    UsageDay("pi", "claude_code", "2026-12-14", 30.0),
                                    UsageDay("old-box", "claude_code", "2026-12-12", 4.0)])
        db.insert_account_windows(self.conn, [AccountWindow((T0 - H).isoformat(), "week", 40, RESET.isoformat()),
                                              AccountWindow(T0.isoformat(), "week", 41, RESET.isoformat()),
                                              AccountWindow(T0.isoformat(), "five_hour", 12, None)])
        series(self.conn, T0 - 2 * H, 30, [38.0, 39.0, 40.0, 41.0, 41.0], [60, 70, 80, 90, 100],
               by_device={"mac": 70.0, "pi": 30.0, "old-box": 4.0}, limit=1500.0)
        st = analytics.status(self.conn, self.cfg, now=T0)
        self.assertEqual(st["limit_source"], "calibrated")
        self.assertEqual(st["limit_usd"], 1500.0)
        self.assertEqual(st["windows"]["week"]["used_pct"], 41)
        self.assertEqual(st["windows"]["five_hour"]["used_pct"], 12)
        devs = {d["id"]: d for d in st["devices"]}
        self.assertEqual(devs["mac"]["week_usd"], 70.0)
        self.assertFalse(devs["mac"]["stale"])
        self.assertTrue(devs["pi"]["stale"])
        self.assertEqual(devs["old-box"]["kind"], "unregistered")
        self.assertEqual(st["forecast"]["method"], "blend")       # 2 h of data, 3 steps: w = 3/4
        self.assertEqual(st["forecast"]["recent_weight"], 0.75)
        for k in ("pace_pct_per_hour", "projected_pct_at_reset", "hits_100_at", "hours_to_100", "basis_hours"):
            self.assertIn(k, st["forecast"])
        import json
        json.dumps(st)   # JSON-able
        txt = analytics.report_text(self.conn, self.cfg, now=T0)
        for needle in ("Account (all devices + web): 41%", "MacBook", "Other devices + web", "Forecast:",
                       "Limit: $1,500 (calibrated)", "Last 2.0 h: account +3 pts"):
            self.assertIn(needle, txt)

    def test_report_hit_line_and_anomaly(self):
        series(self.conn, T0, 10, [float(80 + i // 3) for i in range(40)])
        txt = analytics.report_text(self.conn, self.cfg, now=T0 + 7 * H)
        self.assertIn("at this pace you'll hit 100%", txt)
        add_run(self.conn, T0 + 7 * H, 2.0)
        self.assertIn("! early_reset", analytics.report_text(self.conn, self.cfg, now=T0 + 7.5 * H))

    def test_weeks(self):
        w1 = RESET - dt.timedelta(days=7)
        series(self.conn, w1 - 3 * H, 60, [70.0, 85.0, 80.0], [10, 20, 30], resets=w1)   # odd dip kept in peak
        series(self.conn, T0, 60, [5.0, 6.0], [1, 2])
        add_run(self.conn, T0 + 3 * H, None, 5.0)    # failed fetch: ignored
        ws = analytics.weeks(self.conn, self.cfg)
        self.assertEqual(len(ws), 2)
        self.assertEqual(ws[0]["resets_at"], RESET.isoformat())
        self.assertEqual(ws[0]["polls"], 2)
        self.assertEqual(ws[1]["final_account_pct"], 80.0)
        self.assertEqual(ws[1]["peak_account_pct"], 85.0)
        self.assertEqual(ws[1]["local_usd"], 30)
        for k in ("week_start", "resets_at", "final_account_pct", "peak_account_pct", "local_usd", "local_pct",
                  "other_pct", "by_device", "polls"):
            self.assertIn(k, ws[0])
        self.assertEqual(len(analytics.weeks(self.conn, self.cfg, limit=1)), 1)

    def test_weeks_local_only_from_known_reset(self):
        from usage_poller.models import UsageDay
        series(self.conn, T0, 60, [5.0, 6.0], [1, 2])      # current week (reset Dec 17 19:00), polled
        db.upsert_usage(self.conn, [
            UsageDay("laptop", "claude_code", "2026-12-12", 10.0),   # week ending Dec 17: covered by polls
            UsageDay("laptop", "claude_code", "2026-12-09", 30.0),   # week Dec 3..10
            UsageDay("pi", "claude_code", "2026-12-03", 15.0),
            UsageDay("laptop", "claude_code", "2026-11-26", 7.0),    # week Nov 26..Dec 3
        ])
        ws = analytics.weeks(self.conn, self.cfg)
        self.assertEqual([w["resets_at"] for w in ws],
                         [RESET.isoformat(), "2026-12-10T19:00:00+00:00", "2026-12-03T19:00:00+00:00"])
        self.assertEqual([w["polls"] for w in ws], [2, 0, 0])
        self.assertFalse(ws[0]["local_only"])
        w = ws[1]
        self.assertTrue(w["local_only"])
        self.assertEqual(w["week_start"], "2026-12-03T19:00:00+00:00")
        self.assertEqual((w["final_account_pct"], w["other_pct"], w["peak_account_pct"]), (None, None, None))
        self.assertEqual((w["local_usd"], w["by_device"]), (45.0, {"laptop": 30.0, "pi": 15.0}))
        self.assertEqual(w["local_pct"], round(100 * 45 / 1950, 1))
        self.assertEqual(ws[2]["local_usd"], 7.0)
        self.assertEqual(len(analytics.weeks(self.conn, self.cfg, limit=2)), 2)

    def test_weeks_reset_from_account_windows_only(self):
        from usage_poller.models import AccountWindow, UsageDay
        db.insert_account_windows(self.conn, [AccountWindow(T0.isoformat(), "week", 5, RESET.isoformat())])
        db.upsert_usage(self.conn, [UsageDay("laptop", "claude_code", "2026-12-09", 3.0)])
        ws = analytics.weeks(self.conn, self.cfg)
        self.assertEqual([(w["week_start"], w["resets_at"]) for w in ws],
                         [("2026-12-03T19:00:00+00:00", "2026-12-10T19:00:00+00:00")])

    def test_weeks_configured_reset_and_iso_fallback(self):
        from usage_poller.models import UsageDay
        db.upsert_usage(self.conn, [UsageDay("laptop", "claude_code", "2026-12-09", 3.0),    # a Wednesday
                                    UsageDay("laptop", "claude_code", "2026-12-10", 4.0)])   # a Thursday
        cfg = make_cfg()
        cfg.timezone = "America/New_York"
        cfg.raw["hub"]["week_reset"] = "thu 00:30"
        ws = analytics.weeks(self.conn, cfg)
        self.assertEqual([(w["week_start"], w["local_usd"]) for w in ws],
                         [("2026-12-10T05:30:00+00:00", 4.0), ("2026-12-03T05:30:00+00:00", 3.0)])
        self.assertEqual(ws[0]["resets_at"], "2026-12-17T05:30:00+00:00")
        del cfg.raw["hub"]["week_reset"]
        ws = analytics.weeks(self.conn, cfg)        # ISO week: Monday Dec 7 00:00 New York
        self.assertEqual([(w["week_start"], w["local_usd"]) for w in ws], [("2026-12-07T05:00:00+00:00", 7.0)])
        with self.assertRaises(ValueError):
            analytics.parse_week_reset("someday 10:00")


class HeadroomTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.cfg = config.load(data={"hub": {"db": ":memory:", "limit_usd": 1000},
                                     "accounts": [{"id": "a", "source": "none"}, {"id": "b", "source": "none"},
                                                  {"id": "c", "source": "none"}, {"id": "d", "source": "none"}],
                                     "alerts": {"notify": []}})

    def test_all_accounts_sorted_by_headroom(self):
        series(self.conn, T0, 10, [float(60 + i // 3) for i in range(40)], account="a")   # busy, ~2 pts/h
        last = series(self.conn, T0, 10, [20.0] * 40, account="b")
        add_run(self.conn, T0 - dt.timedelta(days=10), 99.0, resets=T0 - dt.timedelta(days=8), account="c")
        hr = analytics.headroom(self.conn, self.cfg, now=last)
        self.assertEqual([h["account"] for h in hr], ["c", "b", "a", "d"])
        c, b, a, d = hr
        self.assertEqual(c["used_pct"], 0.0)                                  # its week has reset since
        self.assertGreater(analytics.parse(c["resets_at"]), last)
        self.assertEqual((b["used_pct"], b["hours_to_100"]), (20.0, None))
        self.assertLess(b["projected_pct_at_reset"], 100)
        self.assertEqual(a["used_pct"], 73.0)
        self.assertIsNotNone(a["hours_to_100"])
        self.assertEqual(d, {"account": "d", "used_pct": None, "resets_at": None, "hours_to_100": None,
                             "projected_pct_at_reset": None})
        for k in ("account", "used_pct", "resets_at", "hours_to_100", "projected_pct_at_reset"):
            self.assertIn(k, hr[0])
        st = analytics.status(self.conn, self.cfg, "b", now=last)
        self.assertEqual([h["account"] for h in st["headroom"]], ["c", "b", "a", "d"])

    def test_account_windows_newer_than_polls(self):
        from usage_poller.models import AccountWindow
        add_run(self.conn, T0, 50.0, account="a")
        db.insert_account_windows(self.conn, [AccountWindow((T0 + H).isoformat(), "week", 55.0, RESET.isoformat(),
                                                            account="a")])
        self.assertEqual(analytics.headroom(self.conn, self.cfg, now=T0 + H)[0]["used_pct"], 55.0)


if __name__ == "__main__":
    unittest.main()
