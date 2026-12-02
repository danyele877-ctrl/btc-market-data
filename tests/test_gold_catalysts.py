import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from gold_catalysts import (bias_messages, calendar_rows, direction_vote, iso, news_rows,
                            scheduled_messages, series_window, settle, tick)
from gold_notifications import settings

STAMP = int(datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc).timestamp())


def release(published=STAMP,kind="NFP"):
    return dict(id=kind,kind=kind,source="BLS",title="Rapporto lavoro",
                source_url="https://www.bls.gov/news.release/archives/empsit_12042026.htm",
                event_at=published,status="RELEASED",bias=None,reactions={})


def bars(start, price, acceleration, volume=10):
    rows = {}
    for minute in range(-20,62):
        close = start+minute*60
        px = price*(1+max(0,minute)*acceleration)
        rows[close]=[close-60,px,px,px,px,volume if minute<=0 else volume*2]
    return rows


def quote(end, px):
    return {"book_source":"OKX_EEA_WS","book":{"ts":int(end*1000),
            "bids":[[str(px-0.05)]],"asks":[[str(px+0.05)]]}}


class GoldCatalystTests(unittest.TestCase):
    def test_bls_atom_uses_embargo_time_never_staging(self):
        atom=b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
          <title>Payroll employment rises</title>
          <link href="https://www.bls.gov/news.release/archives/empsit_12042026.htm"/>
          <published>2026-12-04T07:51:08.289-05:00</published>
          </entry></feed>"""
        self.assertEqual(list(news_rows("NFP",atom,STAMP-1)),[])
        got = list(news_rows("NFP",atom,STAMP+1))
        self.assertEqual(got[0]["published_at"],iso(STAMP))
        self.assertEqual(got[0]["kind"],"NFP")
        self.assertEqual(list(news_rows("NFP",atom.replace(b"www.bls.gov",b"www.bls.gov.example"),STAMP+1)),[])
        self.assertEqual(list(news_rows("NFP",atom.replace(b"12042026",b"12032026"),STAMP+1)),[])

    def test_fed_statement_but_not_scheduling_or_discount_rate_minutes(self):
        def asrss(title,url):
            return f'''<rss><channel><item><title>{title}</title><link>{url}</link>
            <pubDate>Fri, 04 Dec 2026 13:30:00 GMT</pubDate></item></channel></rss>'''.encode()
        url="https://www.federalreserve.gov/newsevents/pressreleases/monetary20261204a.htm"
        self.assertEqual(list(news_rows("FED", asrss("Federal Reserve issues FOMC statement",url),STAMP+20))[0]["kind"],"FOMC")
        for title in ("Minutes of the Board's discount rate meetings","Federal Reserve announces tentative FOMC schedule"):
            self.assertEqual(list(news_rows("FED", asrss(title,url),STAMP+20)),[])

    def test_both_metals_and_live_book_required_for_long_or_short(self):
        for sign, side in ((1,"LONG"),(-1,"SHORT")):
            now=STAMP+68
            gold={s:r for s,r in bars(STAMP,4000,sign*.001).items() if s<=now}
            silver={s:r for s,r in bars(STAMP,44,sign*.0005).items() if s<=now}
            q=quote(now,gold[max(gold)][4])
            event=release()
            self.assertEqual(direction_vote(event,gold,silver,q,now)[0],side)
            self.assertIsNone(direction_vote(event,gold,{},q,now)[0])
            self.assertIsNone(direction_vote(event,gold,silver,quote(now-9,gold[max(gold)][4]),now)[0])
            self.assertIsNone(direction_vote(event,gold,silver,quote(now,gold[max(gold)][4]*1.01),now)[0])
            zero={k:[*v[:5],0] for k,v in silver.items()}
            self.assertIsNone(direction_vote(event,gold,zero,q,now)[0])
            self.assertIsNone(direction_vote(event,gold,silver,q,STAMP+241)[0])

    def test_reactions_require_exact_closed_windows(self):
        event=release()
        gold=bars(STAMP,4000,.001); silver=bars(STAMP,44,.0005)
        settle(event,gold,silver,STAMP+30*60)
        self.assertEqual(set(event["reactions"]),{"5","15","30"})
        self.assertAlmostEqual(event["reactions"]["5"]["xau"],.005)
        self.assertAlmostEqual(event["reactions"]["5"]["relative"],.0025)
        del silver[STAMP+45*60]
        settle(event,gold,silver,STAMP+60*60)
        self.assertIsNone(event["reactions"]["60"]["xag"])
        self.assertIsNone(series_window(silver,STAMP,STAMP+60*60))

    def test_benchmark_reaction_retries_incomplete_horizon(self):
        event=release()
        gold=bars(STAMP,4000,.001); silver=bars(STAMP,44,.0005)
        settle(event,gold,{},STAMP+5*60)
        self.assertIsNone(event["reactions"]["5"]["xag"])
        settle(event,gold,silver,STAMP+5*60+20)
        self.assertAlmostEqual(event["reactions"]["5"]["xag"],.0025)

    def test_neutral_reminder_and_historical_no_backlog(self):
        when=STAMP-1800
        data={"retrieved_at":iso(when),"events":[{"kind":"NFP","source":"BLS","status":"OFFICIAL_ARCHIVE","scheduled_at":iso(STAMP)}]}
        rows=list(calendar_rows(data,when))
        self.assertIsNone(rows[0]["bias"])
        event=list(scheduled_messages({"events":[*rows,dict(rows[0],kind="PCE",source="BEA")]},when))
        self.assertEqual(len(event),1)
        self.assertIn("Nessun bias",event[0][2])
        self.assertEqual(list(scheduled_messages({"events":rows},when,{rows[0]["id"]+":1800":{}})),[])
        with tempfile.TemporaryDirectory() as root:
            out=tick(Path(root),{},STAMP+150,[release()],{},boot=STAMP+30)
        self.assertIsNone(out["events"][0]["bias"])
        self.assertEqual(list(bias_messages(out,STAMP+150,STAMP+30)),[])

    def test_directional_bundle_deduplicates_timestamp_and_expires(self):
        event=dict(release(),bias="SHORT",bias_at=STAMP+60,
                   evidence={"xau":-.001,"xag":-.0006,"volume_ratio":2})
        data={"generated_at":STAMP+61,"events":[event,dict(event, id="PCE",kind="PCE")]}
        sent=list(bias_messages(data,STAMP+62,STAMP-1))
        self.assertEqual(len(sent),1)
        self.assertIn("non trigger",sent[0][2])
        self.assertEqual(sent[0][3],STAMP+240)
        self.assertEqual(list(bias_messages(data,STAMP+62,STAMP+1)),[])
        self.assertEqual(list(bias_messages(dict(data,generated_at=STAMP+241),STAMP+241,STAMP-1)),[])

    def test_only_dedicated_gold_credentials_are_accepted(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN":"1:pleasedontuse","TELEGRAM_CHAT_ID":"1"},clear=True):
            self.assertIsNone(settings())


if __name__ == "__main__":
    unittest.main()
