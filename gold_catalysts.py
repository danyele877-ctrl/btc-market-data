"""Verified macro release register. Direction means observed reaction, not an order."""
import hashlib
import logging
import math
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from gold_history import INST, request
from gold_quotes import load, snapshot
from gold_tracking import save

TZ = ZoneInfo("Europe/Rome")
ET = ZoneInfo("America/New_York")
XAG = "XAG-USD_UM_XPERP-310509"
HORIZONS = (5, 15, 30, 60)
MAX_BIAS_AGE = 240
MAX_SNAPSHOT_AGE = 35
RETENTION = 30 * 86400
REACTION_MAX_AGE = 109 * 60
FEEDS = {
    "FED": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "BEA": "https://apps.bea.gov/rss/rss.xml",
    "CPI": "https://www.bls.gov/feed/cpi.rss",
    "NFP": "https://www.bls.gov/feed/empsit.rss",
}
CALENDAR_URLS = {
    "FED": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
    "BEA": "https://www.bea.gov/news/schedule",
    "BLS": "https://www.bls.gov/schedule/news_release/",
}
HOSTS = {"FED": {"www.federalreserve.gov"}, "BEA": {"www.bea.gov"},
         "CPI": {"www.bls.gov", "blsmon1.bls.gov"},
         "NFP": {"www.bls.gov", "blsmon1.bls.gov"}}
ATOM = "{http://www.w3.org/2005/Atom}"


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def numeric(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def official_url(source, url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.hostname in HOSTS[source]
                and parsed.username is None and parsed.password is None and parsed.port in (None, 443))
    except (KeyError, ValueError, TypeError):
        return False


def material_kind(source, title, url):
    path = urlsplit(url).path.lower()
    if source == "FED" and re.fullmatch(r"/newsevents/pressreleases/monetary\d{8}[a-z]\.htm", path):
        if re.search(r"\bissues FOMC statement\b", title, re.I):
            return "FOMC"
        if re.search(r"\bminutes of the Federal Open Market Committee\b", title, re.I):
            return "FOMC_MINUTES"
    if source == "BEA" and re.match(r"^/news/20\d\d/", path):
        if re.match(r"Personal Income and Outlays\b", title, re.I):
            return "PCE"
        if re.match(r"(Gross Domestic Product|GDP)\b", title, re.I) and not re.search(
            r"\b(county|region|state|territor|industry)", title, re.I
        ):
            return "GDP"
    if source in ("CPI", "NFP"):
        prefix = {"CPI": "cpi", "NFP": "empsit"}[source]
        if re.fullmatch(rf"/news\.release/archives/{prefix}_\d{{8}}\.htm", path):
            return source
    return None


def news_rows(source, body, now):
    """Emit only directly attributed, material releases; never trust HTML as content."""
    if len(body) > 1024 * 1024 or b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
        raise ValueError("invalid feed size or DTD")
    root = ElementTree.fromstring(body)
    atom = root.tag == ATOM + "feed"
    entries = root.findall(ATOM + "entry") if atom else root.findall("./channel/item")
    for item in entries[:60]:
        prefix = ATOM if atom else ""
        title = " ".join(item.findtext(prefix + "title", "").split())[:280]
        link = item.find(prefix + "link")
        url = (link.attrib.get("href") if atom else link.text) if link is not None else None
        if not title or not isinstance(url, str) or not official_url(source, url.strip()):
            continue
        url = urlsplit(url.strip())._replace(query="", fragment="").geturl()
        kind = material_kind(source, title, url)
        if not kind:
            continue
        raw_stamp = item.findtext(prefix + ("published" if atom else "pubDate"), "")
        try:
            stamp = datetime.fromisoformat(raw_stamp) if atom else parsedate_to_datetime(raw_stamp)
            if stamp.tzinfo is None:
                continue
            if source in ("CPI", "NFP"):
                # Atom's published field is a staging timestamp (often 07:55 ET).
                # BLS's official PFEI dissemination rule is 08:30 Eastern, checked
                # against the dated archive URL. Never alert from the staging time.
                day = datetime.strptime(urlsplit(url).path[-12:-4], "%m%d%Y").date()
                if stamp.astimezone(ET).date() != day:
                    continue
                stamp = datetime.combine(day, datetime.min.time().replace(hour=8, minute=30), tzinfo=ET)
            published = stamp.timestamp()
        except (ValueError, TypeError, OverflowError):
            continue
        if not 0 <= now - published <= RETENTION:
            continue
        key = hashlib.sha256(url.encode()).hexdigest()[:20]
        yield dict(id="release:" + key, kind=kind, source="BLS" if source in ("CPI","NFP") else source,
                   title=title, source_url=url, published_at=iso(published),
                   event_at=published, detected_at=iso(now), status="RELEASED", bias=None,
                   reason="In attesa di conferma della reazione di oro e argento", reactions={})


def collect(source, now):
    url = FEEDS[source]
    accept = "*/*" if source == "BEA" else "application/rss+xml, application/atom+xml, application/xml"
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 GoldRadarResearch/1.0", "Accept": accept,
                               "Cache-Control": "no-cache"})
    with urlopen(req, timeout=7) as reply:
        upstream_verified = reply.geturl() == FEEDS["BEA"] if source=="BEA" else official_url(source, reply.geturl())
        if reply.status != 200 or not upstream_verified:
            raise ValueError("upstream not verified")
        result = list(news_rows(source, reply.read(1024 * 1024 + 1), now))
    # Around release time, verify BLS's dated destination also serves a real
    # published release; the staged Atom metadata is not sufficient by itself.
    if source in ("CPI", "NFP"):
        result = [row for row in result if now-row["event_at"]>MAX_BIAS_AGE or active_bls_publication(row)]
    return result


def active_bls_publication(row):
    try:
        req = Request(row["source_url"], headers={"User-Agent":"Mozilla/5.0 GoldRadarResearch/1.0",
                                                 "Accept":"text/html","Cache-Control":"no-cache"})
        with urlopen(req, timeout=5) as reply:
            if reply.status != 200 or reply.geturl() != row["source_url"]:
                return False
            content = reply.read(163840).lower()
            needle = b"consumer price index" if row["kind"]=="CPI" else b"employment situation"
            return needle in content and len(content)>8000
    except (OSError,ValueError):
        return False


def calendar_rows(calendar, now):
    try:
        age = now - datetime.fromisoformat(calendar["retrieved_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return
    if not 0 <= age < 7200:
        return
    for event in calendar.get("events", []):
        kind, source = event.get("kind"), event.get("source")
        if kind not in {"FOMC", "FOMC_PRESS", "CPI", "NFP", "PCE", "GDP"} or source not in CALENDAR_URLS:
            continue
        if event.get("status") not in {"TIMESTAMP_PARSED", "OFFICIAL_ARCHIVE"}:
            continue
        try:
            when = datetime.fromisoformat(event["scheduled_at"])
            if when.tzinfo is None:
                continue
            actual = when.timestamp()
        except (KeyError, TypeError, ValueError):
            continue
        if not -600 <= actual-now <= RETENTION:
            continue
        source_url = event.get("source_url") or CALENDAR_URLS[source]
        host_source = "CPI" if source == "BLS" else source
        if not official_url(host_source, source_url):
            continue
        # Same key prefix as the existing macro queue. Already sent reminders
        # remain deduped across the upgrade; archive-backed BLS is now included.
        stamp = event["scheduled_at"]
        yield dict(id=f"macro:{kind}:{stamp}", kind=kind, source=source,
                   source_url=source_url, title=str(event.get("title") or kind)[:280],
                   event_at=actual, scheduled_at=iso(actual), status="SCHEDULED", bias=None,
                   reason="Solo calendario: nessuna direzione prima della pubblicazione", reactions={})


def xau_series(root, now):
    data = load(root / "market_view.json").get("series", {}).get("1m", {})
    if not 0 <= now - data.get("captured_at", 0) <= 150:
        return {}
    return {int(row[0])+60: row for row in data.get("bars", [])
            if len(row) == 6 and 0 <= now - (row[0]+60) and row[0] % 60 == 0}


def xag_series(now):
    rows = request("/market/candles", instId=XAG, bar="1m", limit="110")
    out = {}
    for raw in rows:
        try:
            start = int(raw[0]) // 1000
            values = [float(v) for v in raw[1:6]]
            if (raw[8] != "1" or int(raw[0]) != start*1000 or start % 60 or start+60 > now
                    or not all(math.isfinite(v) for v in values) or min(values[:4]) <= 0 or values[4] < 0):
                continue
            out[start+60] = [start, *values]
        except (IndexError, ValueError, TypeError):
            continue
    return out


def series_window(series, start, end, require_volume=True):
    """Return price change using fully closed contiguous minute intervals."""
    if start % 60 or end % 60 or end <= start:
        return None
    slots = [series.get(t) for t in range(start, end+60, 60)]
    if not slots or any(r is None for r in slots):
        return None
    p0, p1 = numeric(slots[0][4]), numeric(slots[-1][4])
    volumes = [numeric(r[5]) for r in slots[1:]]
    if not p0 or not p1 or any(v is None or v<0 for v in volumes) or require_volume and not sum(volumes):
        return None
    return p1/p0-1


def direction_vote(event, gold, silver, quote, now):
    """Short-lived high-specificity reaction diagnostic. Unknown inputs fail closed."""
    stamp = event["event_at"]
    age = now-stamp
    if not 0 <= age <= MAX_BIAS_AGE:
        return None, "Finestra del preavviso conclusa", {}
    anchor = int(stamp)//60*60
    end = max(gold.keys() & silver.keys(), default=0)
    # First eligible close never includes an intrabar partial after the release.
    first_close = math.ceil(stamp/60)*60 + (60 if stamp % 60 == 0 else 0)
    if not first_close <= end or not 0 <= now-end <= 90:
        return None, "Candele XAU e XAG chiuse, fresche e allineate non ancora disponibili", {}
    xau = series_window(gold, anchor, end)
    xag = series_window(silver, anchor, end)
    vols = [numeric(gold.get(t, [None]*6)[5]) for t in range(anchor-19*60, anchor+60, 60)]
    current = [numeric(gold.get(t,[None]*6)[5]) for t in range(anchor+60,end+60,60)]
    if (xau is None or xag is None or any(v is None for v in vols+current)
            or not current or not statistics.median(vols)):
        return None, "Volume o storico di confronto non disponibile", {}
    volume_ratio = statistics.mean(current)/statistics.median(vols)
    evidence = dict(xau=xau,xag=xag,volume_ratio=volume_ratio,bar_close_at=iso(end))
    if abs(xau)<0.0005 or abs(xag)<0.00025 or volume_ratio<1.5 or xau*xag<=0:
        return None, "Movimento, volume o conferma dell’argento insufficienti", evidence
    if abs(xau)>0.0040:
        return None, "Movimento XAU già esteso: non inseguire", evidence
    try:
        book = quote["book"]
        bid, ask = float(book["bids"][0][0]), float(book["asks"][0][0])
        mid = (bid+ask)/2
        if (quote.get("book_source") not in ("OKX_EEA_WS","OKX_EEA_REST")
                or not math.isfinite(mid) or not 0 < bid <= ask
                or not 0 <= now-int(book["ts"])/1000 <= 8
                or (ask-bid)/mid>0.0005 or abs(mid/gold[end][4]-1)>0.001):
            raise ValueError("book quality")
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None, "Book XAU non fresco, spread ampio o movimento già esteso", evidence
    evidence["spread"] = (ask-bid)/mid
    return ("LONG" if xau>0 else "SHORT"), "XAU e argento concordi; volume XAU sopra la norma", evidence


def settle(event, gold, silver, now):
    stamp = event["event_at"]
    anchor = int(stamp)//60*60
    for m in HORIZONS:
        end = math.ceil((stamp+m*60)/60)*60
        previous = event["reactions"].get(str(m), {})
        if previous.get("xag") is not None or end > now:
            continue
        xau = previous.get("xau")
        if xau is None:
            xau = series_window(gold,anchor,end)
        xag = series_window(silver,anchor,end)
        if xau is not None:
            event["reactions"][str(m)] = dict(xau=xau,xag=xag,
                relative=xau-xag if xag is not None else None, close_at=iso(end))
    # Evidence-only hypothesis: identical next complete bar and exit for technical
    # context and catalyst bias. Gross direction check; never label this P/L.
    probe = event.get("comparison")
    if probe and "gross_move_15m" not in probe:
        entry = math.ceil(probe["observed_at"]/60)*60
        end = entry+15*60
        if end <= now and (raw := series_window(gold,entry,end)) is not None:
            probe["gross_move_15m"] = raw
            probe["catalyst_aligned"] = raw*(1 if event["bias"]=="LONG" else -1)>0
            if probe.get("technical") in ("LONG","SHORT"):
                probe["technical_aligned"] = raw*(1 if probe["technical"]=="LONG" else -1)>0


def scheduled_messages(data, now, prior=None):
    groups = {}
    for row in data.get("events", []):
        if row.get("status") == "SCHEDULED":
            actual = row["event_at"]
            if 0 <= now-(actual-1800) <= 600:
                groups.setdefault(int(actual), []).append(row)
    for actual, rows in groups.items():
        key = f"catalyst-scheduled:{actual}"
        if key in (prior or {}) or any(row["id"]+":1800" in (prior or {}) for row in rows):
            continue
        kinds = "/".join(sorted({row["kind"] for row in rows}))
        sources = "/".join(sorted({row["source"] for row in rows}))
        msg = (f"📅 GOLD · Evento in arrivo · {kinds}\n{datetime.fromtimestamp(actual,TZ):%d/%m %H:%M} Italia · {sources}"
               f"\nNessun bias prima della pubblicazione.\n{rows[0]['source_url']}")
        yield key, actual-1800, msg


def bias_messages(data, now, started_at):
    # Sender restarts must not flush a backlog of old bias messages.
    if not 0 <= now-data.get("generated_at",0) <= MAX_SNAPSHOT_AGE:
        return
    groups = {}
    for row in data.get("events", []):
        when = row.get("bias_at",0)
        if (row.get("bias") not in ("LONG","SHORT") or not started_at<=row["event_at"]<=when<=now
                or now-row["event_at"]>MAX_BIAS_AGE):
            continue
        groups.setdefault(int(row["event_at"])//60, []).append(row)
    for minute, rows in groups.items():
        sides = {r["bias"] for r in rows}
        if len(sides) != 1:
            continue
        row = min(rows, key=lambda x: (x["bias_at"], x["kind"]))
        ev = row["evidence"]
        kinds = "/".join(sorted({r["kind"] for r in rows}))
        msg = (f"⚡ GOLD · PREAVVISO NOTIZIA · POSSIBILE {row['bias']}\n"
               f"{kinds} · {row['title']}\nXAU {ev['xau']:+.2%} · Argento {ev['xag']:+.2%} · Volume XAU {ev['volume_ratio']:.1f}×\n"
               f"Reazione osservata, non trigger né ordine.\n{row['source_url']}")
        yield f"catalyst-bias:{minute}", row["bias_at"], msg, row["event_at"]+MAX_BIAS_AGE


def tick(root, state, now, feeds=None, silver=None, boot=None):
    state = state or {}
    events = {e["id"]:e for e in state.get("events", [])
              if e.get("status")=="RELEASED" and 0 <= now-e["event_at"] <= RETENTION}
    if feeds is not None:
        for e in feeds:
            events.setdefault(e["id"], e)
    gold = xau_series(root,now)
    silver = silver or {}
    quote = None
    for e in list(events.values()):
        age = now-e["event_at"]
        boot_eligible = boot is not None and e["event_at"] >= boot
        if age <= REACTION_MAX_AGE:
            settle(e,gold,silver,now)
        if 0 <= age <= MAX_BIAS_AGE and not e["bias"] and boot_eligible:
            if quote is None:
                quote = snapshot(root,now)
            bias, e["reason"], evidence = direction_vote(e,gold,silver,quote,now)
            if evidence:
                e["evidence"] = evidence
            if bias:
                e["bias"], e["bias_at"] = bias, now
                dashboard = load(root/"dashboard.json")
                technical = (dashboard.get("scenarios") or {}).get("5–15 min")
                if not 0 <= now-dashboard.get("generated_at",0) <= 35:
                    technical = None
                e["comparison"] = dict(observed_at=now, technical=technical)
        elif not e["bias"]:
            e["reason"] = "Registrata per analisi; nessun preavviso direzionale nella finestra utile"
    historical = sorted(events.values(),key=lambda x:x["event_at"],reverse=True)[:180]
    upcoming = sorted(calendar_rows(load(root/"calendar_view.json"),now) or [],
                      key=lambda x:x["event_at"])[:12]
    comparable = [e["comparison"] for e in historical if e.get("comparison",{}).get("gross_move_15m") is not None]
    pairs = [p for p in comparable if "technical_aligned" in p]
    return dict(schema_version=1, generated_at=now, research_only=True, instrument=INST,
                benchmark=XAG, horizons_minutes=list(HORIZONS), coverage=state.get("coverage",{}),
                comparison=dict(method="Directional accuracy, same 15m after first available close, no fees or P&L",
                                n=len(comparable), paired_n=len(pairs), technical_correct=sum(p["technical_aligned"] for p in pairs),
                                catalyst_correct=sum(p["catalyst_aligned"] for p in pairs)),
                events=upcoming+historical)


def worker(root):
    root=Path(root)
    path=root/"catalysts.json"
    state=load(path)
    next_poll=next_benchmark=0
    silver={}
    boot=time.time()
    with ThreadPoolExecutor(max_workers=4) as pool:
        while True:
            loop_start=time.time()
            rows=None
            try:
                now=loop_start
                if now>=next_poll:
                    active=any(-90 <= now-e["event_at"] <= 360 for e in calendar_rows(load(root/"calendar_view.json"),now) or ())
                    next_poll=now+(16 if active else 45)
                    rows=[]
                    updates={name:pool.submit(collect,name,now) for name in FEEDS}
                    for name, result in updates.items():
                        try:
                            rows.extend(result.result())
                            state.setdefault("coverage",{})[name]="AVAILABLE"
                        except Exception as exc:
                            state.setdefault("coverage",{})[name]="UNAVAILABLE"
                            logging.info("Gold catalyst source %s unavailable (%s)",name,type(exc).__name__)
                now=time.time()
                latest=[*state.get("events",[]),*(rows or [])]
                if now>=next_benchmark and any(e.get("status")=="RELEASED" and 0 <= now-e["event_at"] <= REACTION_MAX_AGE
                                             and any(e.get("reactions",{}).get(str(m),{}).get("xag") is None
                                                     for m in HORIZONS) for e in latest):
                    next_benchmark=now+35
                    try:
                        silver=xag_series(now)
                    except (OSError,ValueError,TypeError) as exc:
                        logging.info("Gold catalyst XAG unavailable (%s)",type(exc).__name__)
                        silver={}
                state=tick(root,state,time.time(),rows,silver,boot)
                save(path,state)
            except Exception:
                logging.exception("Gold catalyst tick failed")
            time.sleep(max(1,10-(time.time()-loop_start)))
