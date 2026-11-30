"""Read settled OKX funding and closed mark candles for paper accounting."""
import math
from pathlib import Path

from gold_history import INST, request
from gold_quotes import load
from gold_tracking import save

INTERVAL = 8*3600


def settlements(item):
    if "filled_at" not in item or "ended_at" not in item:
        return ()
    step = item["step"]
    lower, upper = item["filled_at"]-step, item["ended_at"]
    return tuple(range(-(-int(lower)//INTERVAL)*INTERVAL, int(upper)+1, INTERVAL))


def amount(item, cache):
    if "ended_at" not in item:
        return None
    entry = item["plan"]["entry_limit"]
    sign = 1 if item["direction"] == "LONG" else -1
    total = 0.
    for stamp in settlements(item):
        settlement = cache.get(str(stamp))
        if not settlement:
            return None
        rate, mark = settlement
        if rate == 0:
            continue
        if (not mark or stamp <= item["filled_at"] or
                stamp >= item["ended_at"]-item["step"]):
            return None
        total -= sign*rate*mark/entry
    return total


def refresh(root, fetch=request):
    root = Path(root)
    ledger = load(root/"paper_ledger.json")
    stamps = {stamp for item in ledger.values() for stamp in settlements(item)}
    path = root/"funding_costs.json"
    cache = load(path)
    needed = {t for t in stamps if str(t) not in cache or
              (cache[str(t)][0] and not cache[str(t)][1])}
    if not needed:
        return cache
    cursor = (max(needed)+1)*1000
    rates = {}
    for _ in range(4):
        rows=fetch("/public/funding-rate-history",instId=INST,limit="100",after=str(cursor))
        if not rows:
            break
        oldest = min(int(r["fundingTime"]) for r in rows)
        if oldest>=cursor:
            break
        cursor=oldest
        for row in rows:
            ts = int(row["fundingTime"])//1000
            if row["instId"]==INST and ts in needed and row.get("realizedRate") not in (None,""):
                rate=float(row["realizedRate"])
                if math.isfinite(rate):
                    rates[ts]=rate
        if oldest<=min(needed)*1000:
            break
    mark_budget=12
    for stamp,rate in sorted(rates.items(),reverse=True):
        mark=None
        if rate and mark_budget:
            mark_budget-=1
            rows=fetch("/market/history-mark-price-candles",instId=INST,bar="1m",limit="3",after=str(stamp*1000))
            for row in rows:
                if int(row[0])==(stamp-60)*1000 and row[5]=="1":
                    price=float(row[4])
                    if math.isfinite(price) and price>0:
                        mark=price
        cache[str(stamp)] = [rate,mark]
    save(path,cache)
    return cache
