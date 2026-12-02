"""Verified catalysts as a separate, read-only SHADOW lane, never trading signals."""
import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import escape, unescape
from math import ceil, isfinite
from statistics import median
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from zec_macro_shadow import EVENTS

UTC = timezone.utc
ROME = ZoneInfo("Europe/Rome")
SPOT, PERP, BTC = "ZEC-USDC", "ZEC-USD_UM_XPERP", "BTC-USDC"
HORIZONS = (5, 15, 30, 60)
MAX_HISTORY = 120
MAX_BODY = 2 * 1024 * 1024
PUBLISH_MAX_AGE = 300
FORUM = "https://forum.zcashcommunity.com/t/nu7-1-polling-results/59819"
FEEDS = {
    "Zcash Foundation": ("https://zfnd.org/feed/", "zec"),
    "Federal Reserve": ("https://www.federalreserve.gov/feeds/press_monetary.xml", "fed"),
    "BLS · CPI": ("https://www.bls.gov/feed/cpi.rss", "cpi"),
    "BLS · Employment Situation": ("https://www.bls.gov/feed/empsit.rss", "nfp"),
    "BEA": ("https://apps.bea.gov/rss/rss.xml", "bea"),
}
ZEC_KINDS = re.compile(
    r"network upgrade|\bNU\s*[1-9](?:\.\d+)?\b|(?:security fixes|security advisory|protocol vulnerability|"
    r"emergency upgrade|consensus (?:bug|failure)|network halt)|(?:shielded.*(?:deposit|withdrawal))",
    re.I,
)
BEA_KINDS = re.compile(r"^(?:Gross Domestic Product|GDP,|Personal Income and Outlays)", re.I)
FED_KINDS = re.compile(r"Federal Reserve issues FOMC statement|implementation note issued|FOMC statement on longer.run goals", re.I)


def iso(value):
    return datetime.fromtimestamp(value, UTC).isoformat()


def parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        try:
            when = datetime.fromisoformat(value)
        except ValueError:
            when = parsedate_to_datetime(value)
        return when.timestamp() if when.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def clean(text):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", text or "")).split())[:250]


def trusted_url(url, host):
    try:
        parsed = urlsplit(url)
        return parsed.scheme == "https" and parsed.netloc == host and bool(parsed.path) and len(url) <= 500
    except ValueError:
        return False


def identity(material):
    return hashlib.sha256(material.encode()).hexdigest()[:28]


def new_event(key, title, source, url, kind, now, *, published=None, scheduled=None):
    return {
        "id": identity(key), "title": title, "source": source, "source_url": url, "kind": kind,
        "published_at": iso(published) if published is not None else None,
        "scheduled_at": iso(scheduled) if scheduled is not None else None,
        "detected_at": iso(now), "bias": None, "reason": "Reazione non ancora misurabile.",
        "reactions": {}, "bias_at": None, "expires_at": None, "observed": None,
        "delivery": "none",
    }


def rss_items(payload, source, topic, now):
    root = ET.fromstring(payload)
    nodes = root.findall("./channel/item")
    if root.tag != "rss" or root.find("./channel") is None:
        raise ValueError("unexpected RSS document")
    if source not in FEEDS:
        raise ValueError("unknown source")
    host = urlsplit(FEEDS[source][0]).netloc
    hosts = (host, "www.bea.gov") if topic == "bea" else (host,)
    for item in nodes[:25]:
        title = clean(item.findtext("title"))
        url = (item.findtext("link") or "").strip()
        published = parse_time(item.findtext("pubDate"))
        if not title or not any(trusted_url(url, host) for host in hosts) or published is None or not 0 <= now - published <= 21 * 86400:
            continue
        if topic == "zec" and not ZEC_KINDS.search(title):
            continue
        if topic == "fed" and not FED_KINDS.search(title):
            continue
        if topic == "bea" and not BEA_KINDS.search(title):
            continue
        # The scheduled FOMC and its implementation note must not produce two
        # news candidates. Existing macro logic also has its own diagnostic alert.
        if topic == "fed" and "implementation note" in title.lower():
            continue
        # An independently announced poll close is calendar context, not a directional headline.
        if topic == "zec" and re.search(r"(?:poll|vote).*open|have your say|voting now open", title, re.I):
            continue
        if topic == "zec" and re.search(r"poll.*result", title, re.I):
            key = "zcash-nu7-1-poll-results" if re.search(r"NU\s*7\.1", title, re.I) else url
            kind = "governance"
        else:
            key, kind = urlsplit(url)._replace(query="", fragment="").geturl(), "news" if topic == "zec" else "macro_release"
            version = re.search(r"Zebra\s+v?(\d+\.\d+\.\d+)\b", title, re.I) if topic == "zec" else None
            if version:
                key = "zebra-release:" + version[1]
            if topic == "bea":
                # GDP and PCE can be released at the same instant.
                key = "bea-release:" + str(int(published // 60))
        yield new_event(key, title, source, url, kind, now, published=published)


def bls_items(payload, source, topic, now):
    atom = "{http://www.w3.org/2005/Atom}"
    root = ET.fromstring(payload)
    if root.tag != atom + "feed" or topic not in ("nfp", "cpi"):
        raise ValueError("unexpected BLS feed")
    for item in root.findall(atom + "entry")[:12]:
        link = item.find(atom + "link")
        url = "" if link is None else link.attrib.get("href", "")
        stamp = parse_time(item.findtext(atom + "published"))
        title = clean(item.findtext(atom + "title"))
        if (stamp is None or not title or not trusted_url(url, "www.bls.gov")
                or not re.fullmatch(r"/news\.release/archives/(?:cpi|empsit)_\d{8}\.htm", urlsplit(url).path)):
            continue
        chosen = next((e for e in EVENTS if e.id.startswith("us-" + topic + "-")
                       and abs(e.at - stamp) <= 3600), None)
        if not chosen:
            # Atom entries sometimes have pre-embargo preparation timestamps.
            # Don't infer a public time in the absence of the dated schedule.
            continue
        when = max(stamp, chosen.at)
        if 0 <= now - when <= 21 * 86400:
            yield new_event("bls-release:" + chosen.id, title, source, url, "macro_release", now, published=when)


ZEBRA = "https://api.github.com/repos/ZcashFoundation/zebra/releases?per_page=4"


def zebra_items(payload, now):
    releases = json.loads(payload)
    if not isinstance(releases, list):
        raise ValueError("unexpected Zebra releases body")
    for item in releases[:4]:
        version = re.fullmatch(r"v?(\d+\.\d+\.\d+)", item.get("tag_name", ""))
        url = item.get("html_url", "")
        if (not version or item.get("draft") or item.get("prerelease") or not trusted_url(url, "github.com")
                or not urlsplit(url).path.startswith("/ZcashFoundation/zebra/releases/tag/")):
            continue
        published = parse_time(item.get("published_at"))
        if published is None or not 0 <= now - published <= 21 * 86400:
            continue
        material = str(item.get("name") or "") + " " + str(item.get("body") or "")
        if not ZEC_KINDS.search(material[:10000]):
            continue
        title = f"Zebra {version[1]} · rilascio ufficiale"
        yield new_event("zebra-release:" + version[1], title, "Zcash Foundation · GitHub", url,
                        "news", now, published=published)


def forum_items(payload, now):
    data = json.loads(payload)
    if data["id"] != 59819:
        raise ValueError("unexpected governance topic")
    for post in data["post_stream"]["posts"]:
        number = post["post_number"]
        if number not in (4, 14) or post["username"] != "aquietinvestor":
            continue
        published = parse_time(post["created_at"])
        if published is None or not 0 <= now - published <= 21 * 86400:
            continue
        # Several community bodies published tallies about the same ballot.
        # The first verified published result anchors the news event; the final
        # governance conclusion is archived as a separate non-alerting update.
        key = "zcash-nu7-1-poll-results" if number == 4 else "zcash-nu7-1-consensus-summary"
        title = "NU7.1 · primo esito consultivo dei possessori" if number == 4 else "NU7.1 · consenso preliminare (nessuna attivazione)"
        kind = "governance" if number == 4 else "governance_update"
        yield new_event(key, title, "Organizzatori NU7.1", f"{FORUM}/{number}", kind, now, published=published)


def calendar_items(now):
    entries = [
        (event.id, event.title, event.source, event.at, "macro_calendar")
        for event in EVENTS if now - 7 * 86400 <= event.at <= now + 30 * 86400
    ]
    vote_at = parse_time("2026-12-01T02:59:00Z")
    if abs(now - vote_at) <= 30 * 86400:
        entries.append(("zec-nu71-poll", "NU7.1 · chiusura del voto consultivo",
                        "https://forum.zcashcommunity.com/t/zcap-poll-now-open-nu7-1/59366", vote_at, "zec_calendar"))
    for key, title, url, scheduled, kind in entries:
        yield new_event(key, title, "Calendario ufficiale", url, kind, now, scheduled=scheduled)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url):
    request = Request(url, headers={
        "User-Agent": "BTC-ZEC-Radar/1.0",
        "Accept": "application/rss+xml, application/json, application/xml, text/xml;q=0.8",
    })
    with build_opener(NoRedirect).open(request, timeout=6) as response:
        payload = response.read(MAX_BODY + 1)
    if len(payload) > MAX_BODY:
        raise ValueError("oversized feed")
    return payload


def rows_for(instruments, stream, now):
    rows = {}
    for row in instruments.get(stream, {}).get("1m", ())[-500:]:
        try:
            close_at = parse_time(row["completed_at"])
            closes = float(row["close"])
            volume = float(row["volume_quote"])
            if (close_at is not None and close_at % 60 == 0 and close_at <= now
                    and closes > 0 and isfinite(closes) and volume >= 0 and isfinite(volume)):
                rows[int(close_at)] = (closes, volume)
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    return rows


def compute_reactions(event_at, zec, btc, now):
    """Start at a closed boundary after publication; never use partial candles."""
    boundary = ceil(event_at / 60) * 60
    result = {}
    for horizon in HORIZONS:
        target = boundary + horizon * 60
        if target > now:
            continue
        if not all(t in zec and t in btc for t in range(boundary, target + 1, 60)):
            continue
        z = zec[target][0] / zec[boundary][0] - 1
        b = btc[target][0] / btc[boundary][0] - 1
        result[str(horizon)] = {"zec_pct": round(z * 100, 4), "btc_pct": round(b * 100, 4),
                                "relative_pct": round((z - b) * 100, 4),
                                "from": iso(boundary), "until": iso(target)}
    return result


def event_bias(published, now, perp, spot, btc):
    """A fresh, confirmed price response, not an inference from headline sentiment."""
    last = int(now // 60 * 60)
    if not 0 <= now - published < PUBLISH_MAX_AGE or now - last > 22:
        return None
    # Compare one or more completely post-release candles with the last close
    # strictly before the release. Insist on aligned source timestamps.
    first = ceil(published / 60) * 60 + 60
    before = ceil(published / 60) * 60 - 60
    if last < first or not all(k in series for series in (perp, spot, btc) for k in range(before, last + 1, 60)):
        return None
    prior = list(range(before - 29 * 60, before + 1, 60))
    if not all(k in spot and k in perp for k in prior):
        return None
    spot_m = median(spot[k][1] for k in prior)
    perp_m = median(perp[k][1] for k in prior)
    if spot_m <= 0 or perp_m <= 0:
        return None
    spot_r = 100 * (spot[last][0] / spot[before][0] - 1)
    perp_r = 100 * (perp[last][0] / perp[before][0] - 1)
    btc_r = 100 * (btc[last][0] / btc[before][0] - 1)
    rel = perp_r - btc_r
    spot_multiple = spot[last][1] / spot_m
    perp_multiple = perp[last][1] / perp_m
    # Reject reversals and late chasing, and require an independent spot reaction.
    direction = 1 if perp_r > 0 else -1
    last_move = direction * (perp[last][0] / perp[last - 60][0] - 1) * 100
    already_extended = (direction * (perp[before][0] / perp[prior[0]][0] - 1) * 100 >= 4.0
                        or direction * (perp[before][0] / perp[before - 10 * 60][0] - 1) * 100 >= 2.0)
    if not (not already_extended and 0.25 <= direction * perp_r <= 1.65 and direction * spot_r >= 0.18
            and direction * rel >= 0.18 and last_move >= 0.04
            and spot_multiple >= 1.8 and perp_multiple >= 1.8):
        return None
    return {
        "bias": "LONG" if direction > 0 else "SHORT", "observed_at": iso(last),
        "zec_pct": round(perp_r, 4), "spot_pct": round(spot_r, 4), "btc_pct": round(btc_r, 4),
        "relative_pct": round(rel, 4), "spot_volume_multiple": round(spot_multiple, 2),
        "xperp_volume_multiple": round(perp_multiple, 2),
    }


def technical_reference(snapshot, now):
    snapshot = snapshot or {}
    captured = parse_time(snapshot.get("captured_at"))
    deadline = parse_time(snapshot.get("feed", {}).get("expires_at"))
    if captured is None or deadline is None or not captured <= now < deadline:
        return None
    return {"captured_at": snapshot["captured_at"], "decision": snapshot.get("decision", {}).get("side"),
            "reason": snapshot.get("decision", {}).get("reason"),
            "engine_ready": snapshot.get("quality", {}).get("engine_ready") is True}


class Catalysts:
    def __init__(self, telegram):
        self.telegram = telegram
        self.boot = time.time()
        self.events = {}
        self.source_status = {}
        self.poll_due = 0
        self.source_due = {}
        # Default container-local state is not restart durable across deployments.
        # Postgres is shared with the existing Telegram ledger; an explicit
        # persistent state path may be used for a single-instance installation.
        self.durable = bool(telegram.postgres_dsn or os.getenv("RADAR_CATALYST_PERSISTENT_SQLITE") == "1"
                            and os.path.isabs(telegram.database))
        self.storage_ok = False
        self.ready = False

    def initialize(self):
        if self.ready or not self.durable:
            return
        try:
            with self.telegram.connection() as (db, param):
                db.execute("CREATE TABLE IF NOT EXISTS zec_catalysts_v1 (id TEXT PRIMARY KEY, anchor BIGINT NOT NULL, payload TEXT NOT NULL)")
                found = db.execute("SELECT id, payload FROM zec_catalysts_v1 ORDER BY anchor DESC LIMIT 200").fetchall()
                for key, payload in found:
                    try:
                        event = json.loads(payload)
                        if event["id"] == key:
                            self.events[key] = event
                    except (KeyError, ValueError, TypeError):
                        continue
            self.storage_ok = self.ready = True
        except Exception:
            self.storage_ok = False

    def save(self, event):
        if not self.ready:
            return
        anchor = parse_time(event["published_at"] or event["scheduled_at"])
        try:
            with self.telegram.connection() as (db, p):
                db.execute(f"""INSERT INTO zec_catalysts_v1 VALUES ({p}, {p}, {p})
                    ON CONFLICT(id) DO UPDATE SET anchor=excluded.anchor,payload=excluded.payload""",
                           (event["id"], int(anchor), json.dumps(event, allow_nan=False)))
            self.storage_ok = True
        except Exception:
            self.storage_ok = self.ready = False

    def poll(self, now):
        self.initialize()
        if now < self.poll_due:
            return
        self.poll_due = now + 45
        sources = {
            "Organizzatori NU7.1": (FORUM + ".json", lambda data: forum_items(data, now)),
            "Zebra · GitHub": (ZEBRA, lambda data: zebra_items(data, now)),
            **{name: (source_url, lambda data, n=name, t=topic:
                       (bls_items if t in ("nfp", "cpi") else rss_items)(data, n, t, now))
               for name, (source_url, topic) in FEEDS.items()}
        }
        def read(item):
            name, (url, parser) = item
            try:
                return name, list(parser(fetch(url))), "ok"
            except Exception:
                return name, [], "unavailable"
        due = [(name, provider) for name, provider in sources.items() if now >= self.source_due.get(name, 0)]
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            batches = list(pool.map(read, due))
        collected = list(calendar_items(now))
        for name, entries, status in batches:
            previous = self.source_status.get(name, {})
            self.source_status[name] = {
                "status": status, "checked_at": iso(now),
                "last_ok_at": iso(now) if status == "ok" else previous.get("last_ok_at"),
            }
            interval = (180 if name == "Zebra · GitHub" else 3600 if name == "Organizzatori NU7.1" else 45)
            self.source_due[name] = now + (max(interval, 90) if status != "ok" else interval)
            collected.extend(entries)
        # When sources report the same ballot, prefer earliest precise publication.
        for event in sorted(collected, key=lambda x: x["published_at"] or x["scheduled_at"]):
            if event["id"] not in self.events:
                self.events[event["id"]] = event
                self.save(event)
        cutoff = now - 21 * 86400
        self.events = {key: event for key, event in self.events.items()
                       if (parse_time(event["published_at"] or event["scheduled_at"]) or 0) >= cutoff}
        if self.ready:
            try:
                with self.telegram.connection() as (db, p):
                    db.execute(f"DELETE FROM zec_catalysts_v1 WHERE anchor < {p}", (int(cutoff),))
            except Exception:
                self.storage_ok = self.ready = False

    def update(self, instruments, now, *, connected, baseline=None):
        self.initialize()
        # Market samples are built from the collector only; no online prices
        # are trusted unless the independent WebSocket is fresh.
        if not connected:
            return
        perp, spot, btc = (rows_for(instruments, stream, now) for stream in (PERP, SPOT, BTC))
        for event in list(self.events.values()):
            at = parse_time(event["published_at"] or event["scheduled_at"])
            if at is None or not at - 600 <= now <= at + 86400:
                continue
            changed = False
            if at <= now <= at + 6 * 3600:
                reactions = compute_reactions(at, perp, btc, now)
                for horizon, sample in reactions.items():
                    if horizon not in event["reactions"]:
                        event["reactions"][horizon] = sample
                        changed = True
            if event["kind"] == "zec_calendar" and at - 600 <= now < at and self.storage_ok:
                self.deliver(event, "schedule", now, at)
            live_window = (event["kind"] in ("news", "governance", "macro_release") and event["published_at"]
                           and self.boot <= at <= now < at + PUBLISH_MAX_AGE)
            if live_window:
                if event["bias"] is None:
                    candidate = event_bias(at, now, perp, spot, btc)
                    if candidate:
                        if event["kind"] != "macro_release" or (
                            (candidate["btc_pct"] > 0) == (candidate["bias"] == "LONG")
                            and abs(candidate["btc_pct"]) >= 0.10
                        ):
                            expires = min(at + PUBLISH_MAX_AGE, parse_time(candidate["observed_at"]) + 55)
                            event.update(bias=candidate["bias"], bias_at=candidate["observed_at"],
                                         expires_at=iso(expires), observed=candidate,
                                         reason="Reazione ZEC spot/X-Perp, volumi anomali e forza relativa vs BTC: preavviso, non ingresso.",
                                         technical_reference=technical_reference(baseline, now))
                            changed = True
                expires = parse_time(event["expires_at"])
                if expires and self.storage_ok and now < expires:
                    # Re-evaluate the live gate on retries; never send an expired reversal.
                    current = event_bias(at, now, perp, spot, btc)
                    if current and current["bias"] == event["bias"]:
                        self.deliver(event, "bias", now, expires)
            if event["bias_at"] and at <= now <= at + 6 * 3600:
                after = event.setdefault("reactions_after_bias", {})
                for horizon, sample in compute_reactions(parse_time(event["bias_at"]), perp, btc, now).items():
                    if horizon not in after:
                        after[horizon] = sample
                        changed = True
            if changed:
                self.save(event)

    def deliver(self, event, phase, now, expires):
        if (event["delivery"] != "none" or not self.telegram.token or not self.telegram.chat_id.isdecimal()
                or now >= expires or time.time() >= expires):
            return
        title = escape(event["title"])
        url = escape(event["source_url"], quote=True)
        if phase == "schedule":
            local = datetime.fromtimestamp(parse_time(event["scheduled_at"]), ROME)
            text = f"📅 <b>EVENTO ZEC · {title}</b>\n{local:%d/%m %H:%M %Z} · Direzione non indicata."
        else:
            pulse = event["observed"]
            text = (f"⚡ <b>NOTIZIA VERIFICATA · POSSIBILE {event['bias']} ZEC</b>\n"
                    f"{title}\nX-Perp {pulse['zec_pct']:+.2f}% · BTC {pulse['btc_pct']:+.2f}% · "
                    f"Volume spot {pulse['spot_volume_multiple']:.1f}×\n"
                    "Preavviso NEWS / SHADOW. Nessun trigger confermato, LIMIT non attivabile.")
        text += f'\n<a href="{url}">Fonte primaria</a>'
        # Isolated from existing Telegram namespaces and fits signed BIGINT.
        slot = -(5 * 10**18 + int(identity(event["id"] + ":" + phase)[:15], 16))
        # Existing reserve/send semantics cover dedupe and uncertain delivery.
        if self.telegram.deliver_context("catalyst_" + phase, slot, text, datetime.fromtimestamp(now, UTC), expires):
            event["delivery"] = "attempted_no_retry"
            self.save(event)

    def current(self):
        now = time.time()
        ordered = sorted(self.events.values(), key=lambda event: event["published_at"] or event["scheduled_at"], reverse=True)
        upcoming = [event for event in reversed(ordered) if event["scheduled_at"] and parse_time(event["scheduled_at"]) > now]
        recent = [event for event in ordered if not event["scheduled_at"] or parse_time(event["scheduled_at"]) <= now]
        snapshots = []
        for event in (upcoming[:12] + recent[:MAX_HISTORY]):
            row = {**event}
            deadline = parse_time(row["expires_at"])
            row["bias_active"] = bool(deadline and now < deadline)
            snapshots.append(row)
        return {
            "schema_version": 1, "generated_at": iso(now), "mode": "SHADOW",
            "status": (
                "warming_up" if not self.source_status else
                "ok" if all(item["status"] == "ok" for item in self.source_status.values()) else
                "partial" if any(item["status"] == "ok" for item in self.source_status.values()) else "degraded"
            ),
            "sources": dict(self.source_status), "durable_delivery": self.storage_ok,
            "telegram_enabled": bool(self.storage_ok and self.telegram.token and self.telegram.chat_id.isdecimal()),
            "benchmark": "BTC-USDC", "event_windows_minutes": list(HORIZONS),
            "events": snapshots,
        }
