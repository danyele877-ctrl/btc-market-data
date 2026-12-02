"""Publish a compact, read-only radar result from the running OKX collector."""

import asyncio
from datetime import datetime, timezone
from math import isfinite

from build_radar_snapshot import build_snapshot, candle_tail
from capture_render_feed import (
    CANDLE_CLOSE_GRACE_SECONDS, HISTORY_MARKETS, HYBRID_MODE, collect_rest_snapshot, now, websocket_window_ready,
)
from render_bridge_publication import BTC_ID, ZEC_SPOT_ID, _timestamp, build_compact_alert
from telegram_alert import TelegramAlert
from zec_catalysts import Catalysts
from zec_continuation_shadow import continuation_candidate
from zec_impulse_shadow import first_impulse
from zec_limit_tracking import (
    LimitTracker, build_limit_plans, live_prebreakout, shadow_live_plan, shadow_microstructure, shadow_prebreakout,
    taker_flow_60s,
)
from zec_macro_shadow import live_macro_context
from zec_sec_news import StrategyNews, market_reactions


def unavailable(reason):
    return {
        "schema_version": 1,
        "prices": {},
        "feed": {"source": HYBRID_MODE, "status": "unavailable", "fresh_at_publication": False},
        "quality": {"engine_ready": False, "required_prices_available": False, "blockers": [reason]},
        "decision": {"side": "NO_SIGNAL", "reason": reason},
    }


def relative_move(btc, zec):
    if len(btc) != 4 or len(zec) != 4 or any(a["completed_at"] != b["completed_at"] for a, b in zip(btc, zec)):
        return None
    return round(100 * (float(zec[-1]["close"]) / float(zec[0]["close"])
                       / (float(btc[-1]["close"]) / float(btc[0]["close"])) - 1), 4)


def relative_spot_context(instruments, now):
    """Use aligned, recent closed minute candles for the ZEC/BTC ratio."""
    end = int(now.timestamp()) // 60 * 60
    closes = []
    for instrument in (BTC_ID, ZEC_SPOT_ID):
        values = {}
        for bar in instruments.get(instrument, {}).get("1m", ())[-18:]:
            try:
                timestamp = _timestamp(bar["completed_at"])
                value = float(bar["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if timestamp is not None and isfinite(value) and value > 0:
                values[timestamp.timestamp()] = value
        closes.append(values)
    btc, zec = closes
    shared = btc.keys() & zec.keys()
    latest = max((time for time in shared if end - 60 <= time <= end), default=None)
    if latest is None:
        return {}
    context = {}
    for minutes in (5, 15):
        start = latest - minutes * 60
        if start in shared:
            context[f"{minutes}m"] = 100 * (zec[latest] / zec[start] / (btc[latest] / btc[start]) - 1)
    return context


def btc_regime(bars):
    if len(bars) != 4:
        return "N/D"
    change = float(bars[-1]["close"]) - float(bars[0]["close"])
    mean_range = sum(float(bar["high"]) - float(bar["low"]) for bar in bars) / 4
    return "Rialzista" if change > mean_range else "Ribassista" if change < -mean_range else "Laterale"


class LiveRadar:
    def __init__(self, feed):
        self.feed = feed
        self.snapshot = None
        self.completed_slot = None
        self.diagnostic_slot = None
        self.diagnostic_snapshot = None
        self.completed_snapshot = None
        self.completed_limit_candles = ()
        self.completed_limit_plans = []
        self.telegram = TelegramAlert()
        self.catalysts = Catalysts(self.telegram)
        self.catalyst_state = self.catalysts.current()
        self.strategy_news = StrategyNews()
        self.limit_tracker = LimitTracker(self.telegram.connection) if self.telegram.postgres_dsn else None
        if self.limit_tracker is None and self.telegram.token and self.telegram.chat_id.isdecimal():
            self.limit_tracker = LimitTracker(self.telegram.connection, prebreakout_only=True)

    def current(self):
        now = datetime.now(timezone.utc)
        if self.snapshot is None:
            return {**unavailable("live_snapshot_pending"), "macro_shadow": live_macro_context({}, now)}
        if not websocket_window_ready(self.feed.microstructure_health()):
            return {**unavailable("live_websocket_not_ready"), "macro_shadow": live_macro_context({}, now)}
        alert = build_compact_alert(self.snapshot, now)
        alert["macro_shadow"] = live_macro_context(self.feed.state["instruments"], now)
        if self.snapshot is self.diagnostic_snapshot:
            alert["quality"]["engine_ready"] = False
            alert["quality"]["blockers"].append("awaiting_fresh_5m_evidence")
            alert["decision"] = {"side": "NO_SIGNAL", "reason": "awaiting_fresh_5m_evidence"}
            return alert
        if self.snapshot is self.completed_snapshot and self.completed_limit_plans and alert["decision"]["side"] in ("LONG", "SHORT"):
            plans = self.completed_limit_plans
            alert.update(limit_plan=plans[0], limit_plans=plans)
        return alert

    async def refresh(self):
        health = self.feed.microstructure_health()
        if not self.feed.health()["websocket_connected"] or not websocket_window_ready(health):
            self.snapshot = None
            return
        reference = datetime.now(timezone.utc)
        slot = int(reference.timestamp()) // 300
        offset = reference.timestamp() % 300
        diagnostic = offset >= 180
        if diagnostic:
            if slot == self.diagnostic_slot and self.snapshot is self.diagnostic_snapshot:
                return
        elif slot == self.completed_slot or offset > 150:
            return
        if not diagnostic and offset < CANDLE_CLOSE_GRACE_SECONDS:
            expected_close = slot * 300_000
            instruments = self.feed.state["instruments"]
            for market in HISTORY_MARKETS:
                rows = instruments.get(market, {}).get("5m", ())
                if not rows or rows[-1]["ts_ms"] + 300_000 != expected_close:
                    # Give the collector time to receive the boundary before copying its cache.
                    await asyncio.sleep(CANDLE_CLOSE_GRACE_SECONDS - offset)
                    break
        # Copy the candle lists on the event loop; the builder validates them
        # and REST supplies independent ticker and derivatives context.
        cache = {
            key: {bar: list(rows) for bar, rows in bars.items()}
            for key, bars in self.feed.state["instruments"].items()
        }
        output, history = await asyncio.to_thread(collect_rest_snapshot, live_instruments=cache)
        health = self.feed.microstructure_health()
        if not self.feed.health()["websocket_connected"] or not websocket_window_ready(health):
            self.snapshot = None
            return
        captured = now()
        output.update(source_mode=HYBRID_MODE, captured_at=captured)
        output["candles"]["payload"]["source_mode"] = HYBRID_MODE
        for key in ("healthz", "candles"):
            output[key]["retrieved_at"] = captured
        output["healthz"]["payload"].update(
            source_mode=HYBRID_MODE,
            websocket_connected=True,
            last_message_at=health.get("last_message_at"),
            last_message_age_seconds=health.get("message_age_seconds"),
            microstructure=health,
        )
        snapshot = await asyncio.to_thread(build_snapshot, output, {}, history)
        self.snapshot = snapshot
        if diagnostic:
            # Refresh quotes and diagnostics without reopening a 5m trigger window.
            self.diagnostic_slot = slot
            self.diagnostic_snapshot = snapshot
            return
        self.diagnostic_snapshot = None
        published_at = datetime.now(timezone.utc)
        close = _timestamp(snapshot["candles_1m_5m"]["ZEC-USD_UM_XPERP"]["5m"]["latest"]["completed_at"])
        # Retry transient quality failures within the same publication window.
        # A healthy NO_SIGNAL completes the slot just as a confirmed trigger does.
        if (
            close is not None
            and int(close.timestamp()) // 300 == slot
            and (alert := build_compact_alert(snapshot, published_at))["quality"]["engine_ready"]
        ):
            self.completed_slot = slot
            self.completed_snapshot = snapshot
            self.completed_limit_candles = candle_tail(output, "ZEC-USD_UM_XPERP", "5m", count=9)
            self.completed_limit_plans = []
            if alert.get("decision", {}).get("side") in ("LONG", "SHORT"):
                plans = build_limit_plans(alert, slot, self.completed_limit_candles)
                btc = candle_tail(output, "BTC-USDC", "5m", count=4)
                zec = candle_tail(output, "ZEC-USDC", "5m", count=4)
                sign = 1 if plans[0]["side"] == "LONG" else -1
                imbalance = (health.get("book") or {}).get("imbalance_top10")
                cvd = (health.get("cvd") or {}).get("1m")
                for plan in plans:
                    plan.update(regime=btc_regime(btc), relative_zec_btc=relative_move(btc, zec))
                    if plan["variant"] == "SHADOW_RETEST" and not plan["reason"]:
                        if not all(isinstance(value, (int, float)) and value * sign > 0
                                   for value in (imbalance, cvd)):
                            plan["reason"] = "retest senza conferma di book e CVD."
                self.completed_limit_plans = plans

    async def run_prebreakout_shadow(self):
        while not self.feed.stop_event.is_set():
            now = datetime.now(timezone.utc)
            service = self.feed.state["service"]
            last_message = service.get("last_message_at")
            if (service.get("connected") and last_message
                    and 0 <= (now - _timestamp(last_message)).total_seconds() <= 30):
                instruments = self.feed.state["instruments"]
                zec = instruments.get("ZEC-USD_UM_XPERP", {})
                health = self.feed.microstructure_health()
                now = datetime.now(timezone.utc)
                minutes = zec.get("1m", ())
                notice = live_prebreakout(now, zec.get("5m", ()), minutes, health)
                if notice is None:
                    candidate = continuation_candidate(now, minutes, health.get("trade_events", ()))
                    if candidate and shadow_microstructure(health, candidate["side"])["aligned"]:
                        notice = candidate
                        notice["taker_flow_60s"] = taker_flow_60s(
                            notice["observed_at"], health.get("trade_events", ()))
                if notice:
                    notice["zec_btc_relative_pct"] = relative_spot_context(instruments, now)
                    await asyncio.to_thread(self.telegram.publish_prebreakout, notice, now)
            await asyncio.sleep(3)

    async def run_impulse_shadow(self):
        while not self.feed.stop_event.is_set():
            now = datetime.now(timezone.utc)
            service = self.feed.state["service"]
            last_message = service.get("last_message_at")
            if (service.get("connected") and last_message
                    and 0 <= (now - _timestamp(last_message)).total_seconds() <= 30):
                impulse = first_impulse(self.feed.state["instruments"], now)
                if impulse:
                    await asyncio.to_thread(self.telegram.publish_impulse_shadow, impulse, now)
            await asyncio.sleep(3)

    async def run_catalysts(self):
        while not self.feed.stop_event.is_set():
            try:
                await asyncio.to_thread(self.catalysts.poll, datetime.now(timezone.utc).timestamp())
                health = self.feed.health()
                micro = self.feed.microstructure_health()
                age = health.get("last_message_age_seconds")
                ready = (health["websocket_connected"] and age is not None and 0 <= age <= 20
                         and websocket_window_ready(micro))
                # Copy lists before yielding to the worker thread; all rows come
                # from the existing OKX Europe candle collector.
                instruments = {
                    instrument: {"1m": list(series.get("1m", ()))}
                    for instrument, series in self.feed.state["instruments"].items()
                }
                reference = datetime.now(timezone.utc).timestamp()
                baseline = self.current() if ready else None
                await asyncio.to_thread(
                    self.catalysts.update, instruments, reference, connected=ready, baseline=baseline,
                )
                self.catalyst_state = self.catalysts.current()
            except Exception:
                # A failed source or persistence cannot stop BASELINE.
                print("Catalyst SHADOW refresh unavailable", flush=True)
            await asyncio.sleep(7)

    async def run_strategy_news(self):
        while not self.feed.stop_event.is_set():
            await asyncio.to_thread(self.strategy_news.poll, datetime.now(timezone.utc))
            now = datetime.now(timezone.utc)
            for uid, published, url, label in self.strategy_news.events(now):
                reactions = market_reactions(self.feed.state["instruments"], published, now)
                await asyncio.to_thread(self.telegram.publish_strategy_news, uid, published,
                                        url, label, reactions, now)
            await asyncio.sleep(15)

    async def run(self):
        while not self.feed.stop_event.is_set():
            try:
                await self.refresh()
                if (
                    self.snapshot is not None and self.snapshot is self.completed_snapshot
                    and self.telegram.token and self.telegram.chat_id
                ):
                    await asyncio.to_thread(
                        self.telegram.publish, self.current(), self.completed_slot, self.completed_limit_candles
                    )
                now = datetime.now(timezone.utc)
                health = self.feed.health()
                connected = health["websocket_connected"]
                age = health.get("last_message_age_seconds")
                macro = live_macro_context(self.feed.state["instruments"] if connected and age is not None
                                           and 0 <= age <= 30 else {}, now)
                if self.limit_tracker:
                    microstructure = self.feed.microstructure_health()
                    zec = self.feed.state["instruments"].get("ZEC-USD_UM_XPERP", {})
                    shadow = None
                    if not self.limit_tracker.prebreakout_only and microstructure.get("connected") and connected:
                        shadow = shadow_live_plan(now, zec.get("5m", []), self.feed.micro_trade_events)
                        if shadow:
                            shadow["microstructure"] = shadow_microstructure(microstructure, shadow["side"])
                            shadow["prebreakout"] = shadow_prebreakout(
                                shadow, zec.get("5m", []), zec.get("1m", []), microstructure
                            )
                    await asyncio.to_thread(
                        self.limit_tracker.update, self.current() if self.snapshot is self.completed_snapshot else {},
                        self.completed_slot,
                        self.completed_limit_candles,
                        list(zec.get("1m", [])),
                        now, shadow, macro if microstructure.get("connected") and connected else None,
                    )
                if macro.get("event") and self.telegram.token and self.telegram.chat_id:
                    await asyncio.to_thread(self.telegram.publish_macro, macro)
                    event = macro["event"]
                    if (connected and age is not None and 0 <= age <= 30
                            and event["id"].startswith(("us-pce-", "us-nfp-", "us-cpi-"))):
                        released_at = _timestamp(event["utc"])
                        if 300 <= (now - released_at).total_seconds() < 900:
                            reactions = market_reactions(self.feed.state["instruments"], released_at, now)
                            if 5 in reactions:
                                await asyncio.to_thread(self.telegram.publish_macro_reaction,
                                                        event, released_at, reactions, now)
            except (Exception, SystemExit) as exc:
                self.snapshot = None
                print(f"Live radar refresh blocked: {exc}", flush=True)
            await asyncio.sleep(15)
