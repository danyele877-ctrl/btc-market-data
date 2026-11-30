"""Aggregate observations in the persistent volume without exporting raw archives."""
import logging
from bisect import bisect_right
from datetime import datetime
import math
from gold_funding_cost import refresh as refresh_funding
import time
from pathlib import Path

from gold_dashboard import summarize
from gold_early_outcomes import settle
from gold_history import INST
from gold_paper_history import backfill
from gold_quotes import load
from gold_tracking import save

DAY = 86400
MODELS = ("early_v1","early_v2","divergence","intermarket","ws_shadow")


def candidates(obs):
    return (obs.get("v1", {}),obs,obs.get("divergence", {}),obs.get("intermarket", {}),obs.get("ws_shadow", {}))


def treasury_context(root, observations, now):
    """Use the last hybrid snapshot captured before the archived signal."""
    from collections import defaultdict
    series = []
    for path in (root/"observations").glob("[0-9]*.json"):
        x = load(path)
        try:
            stamp = datetime.fromisoformat(x["captured_at"]).timestamp()
            daily = x["macro"]["treasury_nominal"]["daily_10y"]
            if len(daily)>=2 and daily[-2][0] < daily[-1][0] <= x["captured_at"][:10]:
                delta = round(100*(float(daily[-1][1])-float(daily[-2][1])),2)
                series.append((stamp,delta))
        except (ValueError,TypeError,KeyError):
            continue
    series.sort()
    dates = [x[0] for x in series]
    subsets = defaultdict(list)
    for obs in observations:
        model = obs.get("intermarket",{})
        if model.get("candidate") not in ("LONG","SHORT"):
            continue
        seen = obs["observed_at"]
        ix = bisect_right(dates,seen)-1
        if ix < 0 or seen-dates[ix]>1800:
            continue
        change=series[ix][1]
        name="rising" if change>0 else "falling" if change<0 else "flat"
        subsets[name].append(obs)
    return {key:dict(observations=len(rows),metrics=summarize(rows,now)["models"]["INTERMARKET"]["outcomes"])
            for key,rows in subsets.items()}

def publish(root, now=None, fetch=backfill):
    root = Path(root)
    now = time.time() if now is None else now
    auxiliary = root / "early_research_cache"
    auxiliary.mkdir(exist_ok=True)
    observations = []
    by_day = {}
    for path in sorted((root/"early").glob("[0-9]*.json")):
        row = load(path)
        if row.get("instrument") != INST or not isinstance(row.get("observed_at"),(float,int)):
            continue
        observations.append(row)
        for key, model in zip(MODELS,candidates(row)):
            age = now-row["observed_at"]
            if model.get("candidate") in ("LONG","SHORT") and 241*60 < age <= 30*DAY and "240" not in row.get("outcomes",{}).get(key,{}):
                day = int(row["observed_at"])//DAY*DAY
                by_day.setdefault(day,[]).append(row)
                break
    covered = 0
    remaining = 4
    for day in sorted(by_day,reverse=True):
        path = auxiliary / (str(day)+".json")
        old = load(path)
        start = day
        end = min(day+DAY+241*60,int(now)//60*60)
        if not old.get("rows") or old.get("through",0) < end:
            if not remaining:
                continue
            remaining -= 1
            bars = fetch("1m",start,end,60)
            rows = [[str(int(t*1000)),str(o),str(h),str(l),str(c),str(v),"0","0","1"] for t,o,h,l,c,v in bars]
            old = {"through":end,"rows":rows}
            save(path,old)
        rows = old.get("rows",[])
        bars = {int(r[0])//1000:r for r in rows}
        for row in by_day[day]:
            entry = (int(row["observed_at"])//60+1)*60
            required = [bars[t] for t in range(entry,entry+240*60,60) if t in bars]
            additions = settle(row,required,now)
            if additions:
                outcomes = row.setdefault("outcomes",{})
                for key, sample in additions.items():
                    outcomes[key] = {**sample, **outcomes.get(key,{})}
                covered += 1
    result = summarize(observations,now)
    for model in result["models"].values():
        for metric in model["outcomes"].values():
            metric["scope"] = "archived_candidates"
    status = load(root/"dashboard.json")
    spreads = {"rest":[],"ws":[]}
    for row in observations:
        paired = row.get("transport_comparison",{})
        if paired.get("status") == "READY":
            for name, samples in spreads.items():
                value = paired.get(name+"_spread")
                if isinstance(value,(float,int)) and math.isfinite(value):
                    samples.append(value)
    result["transport_coverage"]["spreads"] = {k:dict(n=len(v),mean=sum(v)/len(v) if v else None)
                                              for k,v in spreads.items()}
    result.pop("latest",None)
    result["intermarket_treasury_daily_context"] = treasury_context(root,observations,now)
    result.update(instrument=INST,scope="full_collected_archive",generated_at=now,
                  first_observed_at=min((r["observed_at"] for r in observations),default=None),
                  last_observed_at=max((r["observed_at"] for r in observations),default=None),
                  historical_candle_backfills=covered,notifications_configured=bool(status.get("notifications_enabled")))
    save(root/"research_view.json",result)
    return result


def worker(root):
    while True:
        try:
            publish(root)
        except Exception:
            logging.exception("GOLD research aggregate unavailable")
        try:
            refresh_funding(root)
        except Exception:
            logging.exception("GOLD funding costs unavailable")
        time.sleep(900)
