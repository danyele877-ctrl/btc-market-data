"""Performance of recorded paper outcomes, with counts separate from priced trades."""
from collections import Counter, defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from gold_backtest import FEES
from gold_funding_cost import amount as funding_amount

PERIODS = {"24h": 86400, "7d": 604800, "30d": 2592000, "all": None}
ROME = ZoneInfo("Europe/Rome")
PENDING = {"PENDING", "TOUCHED"}
AMBIGUOUS = {"AMBIGUOUS", "STOP_OR_AMBIGUOUS"}


def price_result(item, funding=None):
    state = item["state"]
    if state not in ("STOP", "FINAL_TARGET_TOUCHED", "TIMEOUT") or "filled_at" not in item:
        return None
    p = item["plan"]
    entry, risk = p["entry_limit"], abs(p["entry_limit"] - p["stop"])
    exit_price, end = item.get("exit_price", item.get("last_close")), item.get("ended_at")
    if state == "FINAL_TARGET_TOUCHED" and (exit_price is None or end is None):
        target = next((k for k in ("tp3", "tp2", "tp1") if p.get(k) is not None), None)
        if target not in item.get("targets_touched", {}):
            return None
        exit_price, end = p[target], item["targets_touched"][target]
    if not exit_price or not end or min(entry, exit_price, risk) <= 0 or end < item["filled_at"]:
        return None
    d = 1 if item["direction"] == "LONG" else -1
    gross = d * (exit_price - entry) / entry
    fee = FEES[0] + FEES[1] * exit_price / entry
    adjustment = funding_amount(item,funding) if funding is not None else None
    return dict(funding=adjustment,entry_at=item["filled_at"], exit_at=end, gross=gross, fee=fee, net=gross-fee,
                gross_r=gross*entry/risk, net_r=(gross-fee)*entry/risk)


def metrics(rows, independent=True, funding=None):
    counts = Counter(x["state"] for x in rows)
    entered = sum("entry_crossed_at" in x or "filled_at" in x or
                  x.get("ambiguity", "").startswith("entry_and") for x in rows)
    evaluated = sum(("entry_crossed_at" in x or "filled_at" in x or
                     x.get("ambiguity", "").startswith("entry_and")) or
                    x["state"] not in ("PENDING", "DATA_GAP") for x in rows)
    priced = [v for row in rows if (v := price_result(row,funding)) is not None]
    sample, last = [], -1
    for result in sorted(priced, key=lambda x: (x["entry_at"], x["exit_at"])):
        if not independent or result["entry_at"] >= last:
            sample.append(result)
            last = result["exit_at"]
    equity = gross_equity = peak = 100.
    dd = pnl = high_r = dd_r = 0.
    chart = []
    if sample:
        chart.append([sample[0]["entry_at"],100,0])
    for value in sorted(sample, key=lambda x: x["exit_at"]):
        equity *= 1 + value["net"]
        gross_equity *= 1 + value["gross"]
        peak = max(peak, equity)
        dd = max(dd, 1 - equity / peak)
        pnl += value["net_r"]
        high_r = max(high_r, pnl)
        dd_r = max(dd_r, high_r - pnl)
        chart.append([value["exit_at"],equity,1-equity/peak])
    stride = max(1, len(chart)//100)
    points = chart[::stride] + (chart[-1:] if chart and (len(chart)-1)%stride else [])
    net = [x["net"] for x in sample]
    wins = sum(v > 0 for v in net)
    losses = -sum(v for v in net if v < 0)
    n = len(net)
    funded = [x["net"]+x["funding"] for x in sample if x["funding"] is not None]
    return dict(proposals=len(rows), states=dict(counts), entered=entered, entry_evaluated=evaluated,
                entry_rate=entered/evaluated if evaluated else None, expired=counts["EXPIRED"],
                ambiguous=sum(counts[k] for k in AMBIGUOUS), pending=sum(counts[k] for k in PENDING),
                priced_all=len(priced), n=n, skipped_overlap=len(priced)-n, wins=wins,
                win_rate=wins/n if n else None, profit_factor=sum(v for v in net if v>0)/losses if losses else None,
                expectancy=sum(net)/n if n else None, expectancy_r=pnl/n if n else None, total_r=pnl if n else None,
                max_drawdown=dd if n else None, max_drawdown_r=dd_r if n else None,
                gross_return=gross_equity/100-1 if n else None, net_return=equity/100-1 if n else None,
                fees=sum(x["fee"] for x in sample), capital=equity if n else None, curve=points,
                funding_priced_n=len(funded),expectancy_including_funding=sum(funded)/len(funded) if funded else None)


def session(ts):
    h = datetime.fromtimestamp(ts, ROME).hour
    return "00–07" if h < 7 else "07–14" if h < 14 else "14–22" if h < 22 else "22–24"


def report(rows, period, now, independent=True, funding=None):
    span = PERIODS[period]
    rows = [r for r in rows if r["observed_at"] <= now and (span is None or now-r["observed_at"] <= span)]
    dimensions = defaultdict(list)
    for r in rows:
        model, cohort = r["model"], r["cohort"]
        for group in (("strategy",model,cohort),("cohort",cohort),("direction",r["direction"]),
                      ("strategy_direction",model,cohort,r["direction"]),("session",session(r["observed_at"])),
                      ("regime",r.get("context",{}).get("regime","unknown"))):
            dimensions[group].append(r)
    by_group = defaultdict(dict)
    for label, data in dimensions.items():
        by_group[label[0]]["|".join(label[1:])] = metrics(data, independent, funding)
    return dict(period=period, generated_at=now, instrument="XAU-USD_UM_XPERP-310502",
                research_only=True, normalized_capital=100, costs={"maker":FEES[0],"taker":FEES[1],
                "funding":"separate covered subset, settled OKX rate and prior minute mark close","spread":"not priced","slippage":"not priced"},
                sample_method="nonoverlapping_entries" if independent else "all_observed_outcomes",
                overall=metrics(rows,independent,funding), groups=dict(by_group))
