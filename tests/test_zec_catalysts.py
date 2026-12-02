import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import zec_catalysts as c
from telegram_alert import TelegramAlert


def ts(text):
    return int(datetime.fromisoformat(text).timestamp())


def fixture(at, direction=1):
    before = at - 60
    closes = range(before - 29 * 60, at + 61, 60)
    p = {k: (100, 100) for k in closes}
    s = dict(p)
    b = dict(p)
    p[at + 60] = (100 + 0.6 * direction, 300)
    s[at + 60] = (100 + 0.5 * direction, 240)
    b[at + 60] = (100 + 0.15 * direction, 100)
    return p, s, b


class CatalystTests(unittest.TestCase):
    def setUp(self):
        self.at = ts("2026-12-02T18:00:00+00:00")

    def test_bias_requires_agreement_relative_strength_and_fresh_volume(self):
        for direction, side in ((1, "LONG"), (-1, "SHORT")):
            p, s, b = fixture(self.at, direction)
            with self.subTest(side=side):
                self.assertEqual(c.event_bias(self.at, self.at + 64, p, s, b)["bias"], side)
                self.assertIsNone(c.event_bias(self.at, self.at + 83, p, s, b))
                self.assertIsNone(c.event_bias(self.at, self.at + 301, p, s, b))
                no_spot = dict(s)
                no_spot[self.at + 60] = (100, 100)
                self.assertIsNone(c.event_bias(self.at, self.at + 64, p, no_spot, b))
                no_relative = dict(b)
                no_relative[self.at + 60] = p[self.at + 60]
                self.assertIsNone(c.event_bias(self.at, self.at + 64, p, s, no_relative))
                late = dict(p)
                late[self.at + 60] = (100 + 1.8 * direction, 350)
                self.assertIsNone(c.event_bias(self.at, self.at + 64, late, s, b))
                disconnect = dict(p)
                del disconnect[self.at]
                self.assertIsNone(c.event_bias(self.at, self.at + 64, disconnect, s, b))

    def test_reactions_wait_for_closed_candles_and_fail_closed_on_gap(self):
        prices = {self.at + i * 60: (100 + i / 10, 100) for i in range(63)}
        benchmark = {k: (100, 100) for k in prices}
        self.assertEqual(c.compute_reactions(self.at + 15, prices, benchmark, self.at + 359), {})
        first = c.compute_reactions(self.at + 15, prices, benchmark, self.at + 360)
        self.assertEqual(list(first), ["5"])
        self.assertEqual(first["5"]["from"], c.iso(self.at + 60))
        self.assertAlmostEqual(first["5"]["zec_pct"], 0.4995, places=4)
        self.assertEqual(len(c.compute_reactions(self.at + 15, prices, benchmark, self.at + 3660)), 4)
        del benchmark[self.at + 180]
        self.assertEqual(c.compute_reactions(self.at + 15, prices, benchmark, self.at + 3660), {})

    def test_news_requires_primary_host_published_timestamp_and_material_match(self):
        rss = """
        <rss><channel>
        <item><title>Zebra 7.2.0: Security Fixes</title>
        <link>https://zfnd.org/zebra-7-2-0/</link><pubDate>Wed, 2 Dec 2026 18:00:00 +0000</pubDate></item>
        <item><title>NU7.1 vote open</title>
        <link>https://zfnd.org/new-vote/</link><pubDate>Wed, 2 Dec 2026 18:00:00 +0000</pubDate></item>
        <item><title>New Network Upgrade</title>
        <link>https://zfnd.org.example.com/</link><pubDate>Wed, 2 Dec 2026 18:00:00 +0000</pubDate></item>
        <item><title>Routine project community update</title>
        <link>https://zfnd.org/recap/</link><pubDate>Wed, 2 Dec 2026 18:00:00 +0000</pubDate></item>
        </channel></rss>
        """
        hits = list(c.rss_items(rss, "Zcash Foundation", "zec", self.at + 30))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["published_at"], c.iso(self.at))
        self.assertIsNone(hits[0]["bias"])
        self.assertEqual(list(c.rss_items(rss, "Zcash Foundation", "zec", self.at - 1)), [])

    def test_known_forum_topic_and_organizer_only(self):
        posts = {"post_stream": {"posts": [
            {"post_number": 2, "username": "aquietinvestor", "created_at": c.iso(self.at)},
            {"post_number": 4, "username": "unverified", "created_at": c.iso(self.at)},
            {"post_number": 14, "username": "aquietinvestor", "created_at": c.iso(self.at)},
        ]}}
        with self.assertRaises(ValueError):
            list(c.forum_items(__import__("json").dumps({**posts, "id": 15}), self.at + 60))
        hits = list(c.forum_items(__import__("json").dumps({**posts, "id": 59819}), self.at + 60))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["kind"], "governance_update")

    def test_bls_atom_uses_no_earlier_than_the_official_embargo(self):
        data = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
          <title>Employment situation</title>
          <link href="https://www.bls.gov/news.release/archives/empsit_12042026.htm"/>
          <published>2026-12-04T07:57:00-05:00</published>
          </entry></feed>"""
        at = ts("2026-12-04T13:30:00+00:00")
        self.assertEqual(list(c.bls_items(data, "BLS", "nfp", at - 1)), [])
        release, = c.bls_items(data, "BLS", "nfp", at + 1)
        self.assertEqual(release["published_at"], c.iso(at))

    def test_sb_without_persistence_turns_off_telegram_and_restart_recovers_records(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(c.Catalysts(TelegramAlert()).current()["telegram_enabled"])
        with tempfile.TemporaryDirectory() as temporary:
            db = str(Path(temporary) / "persistent.sqlite3")
            with patch.dict(os.environ, {"RADAR_CATALYST_PERSISTENT_SQLITE": "1",
                                          "RADAR_TELEGRAM_STATE_PATH": db}, clear=True):
                first = c.Catalysts(TelegramAlert())
                first.initialize()
                self.assertTrue(first.storage_ok)
                event = c.new_event("one", "test", "ZF", "https://zfnd.org/p/", "news",
                                    self.at, published=self.at)
                first.save(event)
                new = c.Catalysts(TelegramAlert())
                new.initialize()
                self.assertEqual(new.events[event["id"]], event)

    def test_backlog_never_emits_direction_and_dedup_uses_existing_ledger(self):
        p, s, b = fixture(self.at)
        def as_rows(seq):
            return {"1m": [{"completed_at": c.iso(k), "close": v[0], "volume_quote": v[1]}
                           for k, v in seq.items()]}
        data = {c.PERP: as_rows(p), c.SPOT: as_rows(s), c.BTC: as_rows(b)}
        owner = Mock(token="token", chat_id="123", postgres_dsn=None)
        instance = c.Catalysts(owner)
        instance.initialize = Mock()
        instance.save = Mock()
        instance.storage_ok = True
        event = c.new_event("one", "test", "ZF", "https://zfnd.org/p/", "news",
                            self.at, published=self.at)
        instance.events[event["id"]] = event
        instance.boot = self.at + 1
        with patch.object(c.time, "time", return_value=self.at + 65):
            instance.update(data, self.at + 65, connected=True)
            owner.deliver_context.assert_not_called()
            instance.boot = self.at - 1
            instance.update(data, self.at + 65, connected=True)
            instance.update(data, self.at + 66, connected=True)
        owner.deliver_context.assert_called_once()
        self.assertEqual(event["bias"], "LONG")
        self.assertIn("POSSIBILE LONG", owner.deliver_context.call_args.args[2])
        self.assertIn("LIMIT non attivabile", owner.deliver_context.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
