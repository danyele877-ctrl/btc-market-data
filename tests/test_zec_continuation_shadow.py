import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from telegram_alert import TelegramAlert
from zec_continuation_shadow import continuation_candidate, continuation_result
from zec_limit_tracking import finalize_trial, short_limit_comparison


class ContinuationTests(unittest.TestCase):
    def test_detects_both_directions_only_before_break(self):
        for direction in (1, -1):
            with self.subTest(direction=direction):
                now = datetime.fromtimestamp(1805, timezone.utc)
                points = [(102, 98, 100)]*21 + [
                    (104, 100, 103), (107, 102, 106), (110, 106, 109),
                    (109, 106, 107), (108, 106, 107),
                ]
                if direction == -1:
                    points = [(200-low, 200-high, 200-close) for high, low, close in points]
                bars = [{"completed_at": datetime.fromtimestamp(300+i*60, timezone.utc).isoformat(),
                         "high": high, "low": low, "close": close}
                        for i, (high, low, close) in enumerate(points)]
                trade = {"ts_ms": 1804000, "trade_id": 1, "price": 100+direction*9}
                notice = continuation_candidate(now, bars, [trade])
                self.assertEqual(notice["side"], "LONG" if direction == 1 else "SHORT")
                self.assertEqual(notice["level"], 100+direction*10)
                self.assertIsNone(continuation_candidate(now, bars, [{**trade, "price": notice["level"]}]))
                self.assertIsNone(continuation_candidate(now, bars[:-2]+bars[-1:], [trade]))

    def test_paper_retest_uses_only_complete_post_acceptance_minutes(self):
        notice = {"side": "SHORT", "level": 90, "paper_entry": 91, "invalidation": 94, "paper_tp": 86.5}
        bars = {60: (91, 93, 92, 92), 120: (89, 92, 90, 92), 180: (88, 92, 89, 89),
                240: (86, 90, 88, 89), 300: (85, 89, 87, 88)}
        result = continuation_result(notice, 5, 5, bars)
        self.assertEqual(result["status"], "tp1")
        self.assertTrue(result["filled"])
        self.assertGreater(result["net_r"], 1.4)
        self.assertEqual(result["post_alert_reference"], 92)
        bars[60] = (89, 93, 92, 92)
        self.assertEqual(continuation_result(notice, 5, 5, bars)["status"], "ambiguous")

    def test_telegram_format_and_independent_deduplication(self):
        now = datetime.fromtimestamp(1805, timezone.utc)
        common = {"side": "SHORT", "observed_at": 1805, "price": 92, "level": 90, "invalidation": 94}
        bot = TelegramAlert()
        with patch.object(bot, "deliver_context", return_value=True) as deliver:
            bot.publish_prebreakout(common, now)
            bot.publish_prebreakout({**common, "kind": "continuation", "paper_entry": 91}, now)
            bot.publish_prebreakout({**common, "kind": "continuation", "paper_entry": 91}, now)
        self.assertEqual(deliver.call_count, 2)
        args = deliver.call_args.args
        self.assertEqual(args[0], "continuation")
        self.assertIn("Continuazione SHORT", args[2])
        self.assertIn("LIMIT non attivo", args[2])

    def test_short_comparison_uses_strict_fills_and_skips_overlapping_pairs(self):
        base = {"variant": "BASELINE", "side": "SHORT", "reason": None, "entry": 91, "stop": 95,
                "tp1": 86, "invalidation": 94, "signal_at": 0, "fill_by": 120, "outcome_by": 180,
                "prospective_short_comparison": True}
        far = {**base, "variant": "SHADOW_FAR", "entry": 92}
        bars = {60: (88, 91, 89, 90), 120: (87, 90, 88, 89), 180: (85, 89, 86, 88)}
        plans = [base, far]
        rows = [{"plans": plans, "outcomes": [finalize_trial(p, bars) for p in plans]}]*2
        report = short_limit_comparison(rows)
        self.assertEqual(report["pairs"], 1)
        self.assertEqual(report["overlapping"], 1)
        self.assertEqual(report["variants"]["BASELINE"]["fills"], 0)
