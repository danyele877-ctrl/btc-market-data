"""Experimental continuation prealerts from closed bars and qualified live trades."""

from math import ceil, floor, isfinite
from statistics import median

from render_bridge_publication import _timestamp
from zec_limit_costs import ADVERSE_EXIT_SLIPPAGE_BPS, execution_pnl


def continuation_candidate(now, minutes, trades):
    signal = now.timestamp()
    end = floor(signal / 60) * 60
    try:
        bars = [(_timestamp(row["completed_at"]).timestamp(),
                 *(float(row[key]) for key in ("high", "low", "close"))) for row in minutes[-26:]]
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if len(bars) != 26 or any(t != end - (25-i)*60 or not 0 < lo <= close <= hi or not isfinite(hi)
                              for i, (t, hi, lo, close) in enumerate(bars)):
        return None
    unit = median(hi - lo for _, hi, lo, _ in bars[:20])
    if unit <= 0:
        return None
    tape = [t for t in trades if end*1000 <= t["ts_ms"] <= signal*1000]
    if not tape:
        return None
    latest = max(tape, key=lambda t: (t["ts_ms"], t["trade_id"]))
    if signal - latest["ts_ms"]/1000 > 10:
        return None
    price = float(latest["price"])
    impulse = bars[21:24]
    pullback = bars[24:]
    origin = bars[20][3]
    change = impulse[-1][3] - origin
    sign = 1 if change > 0 else -1
    if abs(change) < 1.5*unit or sign*(impulse[1][3]-impulse[0][3]) <= 0 or sign*(impulse[2][3]-impulse[1][3]) <= 0:
        return None

    level = (max(b[1] for b in impulse) if sign > 0 else min(b[2] for b in impulse))
    extreme = (min(b[2] for b in pullback) if sign > 0 else max(b[1] for b in pullback))
    retrace = sign*(level-extreme) / (sign*(level-origin))
    if not .15 <= retrace <= .65 or not 0 < sign*(level-price) <= .35*unit or sign*(price-pullback[-1][3]) <= 0:
        return None
    if any((b[1] >= level if sign > 0 else b[2] <= level) for b in pullback):
        return None
    if any(sign*(float(t["price"])-level) >= 0 for t in tape):
        return None
    entry = round(level-sign*.10*unit, 2)
    stop = round(extreme-sign*.15*unit, 2)
    risk = sign*(entry-stop)
    if risk <= 0 or sign*(level-entry) <= 0 or min(entry, stop, round(entry+sign*1.5*risk, 2)) <= 0:
        return None
    return {"kind": "continuation", "side": "LONG" if sign > 0 else "SHORT",
            "observed_at": signal, "price": price, "level": level, "invalidation": stop,
            "prior_move_pct": round(sign*100*(price/origin-1), 4),
            "paper_entry": entry, "paper_tp": round(entry+sign*1.5*risk, 2)}


def continuation_result(observation, accepted_at, minutes, bars):
    result = {"status": "missing_data"}
    start = ceil(accepted_at / 60) * 60
    # Use only full minutes inside the evaluation window.
    end = floor((accepted_at + minutes*60)/60)*60
    window = range(start+60, end+1, 60)
    if not window or any(t not in bars or len(bars[t]) < 4 for t in window):
        return result
    initial = bars[window[0]][3]
    if initial is None:
        return result
    sign = 1 if observation["side"] == "LONG" else -1
    result.update(status="level_not_reached",
                  remaining_move_pct=round(sign*100*(bars[end][2]/initial-1), 4),
                  post_alert_reference=initial)
    level, entry, stop, tp = (observation[k] for k in ("level", "paper_entry", "invalidation", "paper_tp"))
    if start > accepted_at:
        if start not in bars:
            return {**result, "status": "missing_data"}
        low, high = bars[start][:2]
        favourable, adverse = (high, low) if sign > 0 else (low, high)
        if sign*(favourable-level) >= 0 or sign*(adverse-stop) <= 0:
            return {**result, "status": "ambiguous"}
    triggered = filled = False
    risk = abs(entry-stop)
    for t in window:
        low, high = bars[t][:2]
        favourable, adverse = (high, low) if sign > 0 else (low, high)
        breaks = sign*(favourable-level) > 0
        stops = sign*(adverse-stop) <= 0
        touches = sign*(adverse-entry) < 0
        hits_tp = sign*(favourable-tp) >= 0
        if not triggered:
            if stops:
                result["status"] = "ambiguous" if breaks else "invalidated"
                return result
            if breaks:
                triggered = True
                trigger_bar = t
                result["status"] = "limit_unfilled"
                if hits_tp:
                    return result
            continue
        if not filled:
            if t > trigger_bar+300:
                break
            if stops or (hits_tp and touches):
                result["status"] = "ambiguous" if touches else "invalidated"
                return result
            if not touches:
                if hits_tp:
                    return result
                continue
            filled = True
        if stops and hits_tp:
            result["status"] = "ambiguous"
            return result
        if stops or hits_tp:
            status, exit_price = ("stop", stop) if stops else ("tp1", tp)
            break
    else:
        status, exit_price = "time_exit", bars[end][2]
    if filled:
        profit, _ = execution_pnl(observation["side"], entry, exit_price,
                                  exit_slippage_bps=0 if status == "tp1" else ADVERSE_EXIT_SLIPPAGE_BPS)
        result.update(status=status, filled=True, net_r=round(profit/risk, 4))
    return result
