"""Fixed-rule paired limit and exit experiments on closed OKX Europe candles."""
import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from gold_backtest import FEES, Series, load_history, regime, v1
from gold_history import INST
from gold_paper import advance
from gold_strategies import FRAMES, SPECS, evaluate, limit_plan

POLICIES = ("fixed", "tp1", "partial", "breakeven", "atr_trailing", "structure_trailing")
ENTRIES = ("original", "near_atr", "ema", "vwap", "fibonacci", "structure", "confirmed_retest")
SHORT_VALID = (300, 900, 1800, 3600)
LONG_VALID = (21600, 43200)
BOUNDARIES = ("2026-11-04T00:00:00", "2026-11-16T00:00:00", "2026-11-27T17:25:00")


def variant(plan, frame, slow, d, rule):
    if rule in ("original","confirmed_retest"):
        return plan
    support, resistance = frame["support"], frame["resistance"]
    level = {"near_atr":frame["close"]-d*.12*frame["atr"],
             "ema":frame["ema"],"vwap":frame["vwap"],
             "fibonacci":resistance-(resistance-support)*.382 if d>0 else support+(resistance-support)*.382,
             "structure":support if d>0 else resistance}[rule]
    if d*(frame["close"]-level) <= 0:
        return None
    return limit_plan(d,frame,slow,level,rule,plan.get("validity_seconds",900),"rr3" in plan and plan["rr3"]>=3.9)


def missed_direction(before, after, direction, atr):
    if not after or atr<=0:
        return False
    favorable = max(b[2] for b in after)-before if direction>0 else before-min(b[3] for b in after)
    return favorable >= atr


def walk(source, signal, plan, when, validity, policy, atr, confirm=False, cached=None):
    direction = signal["candidate"]
    d = 1 if direction=="LONG" else -1
    step = source.step
    start = int(when//step+1)*step
    expires = start+validity
    holding = signal["holding_seconds"]
    entry, original_stop = plan["entry_limit"],plan["stop"]
    stop = original_stop
    targets = [plan[k] for k in ("tp1","tp2","tp3") if plan.get(k) is not None]
    if cached is None:
        cached=source.slice(start,expires+holding)
    if confirm:
        next_bar = cached[0] if cached else None
        if (not next_bar or next_bar[0]!=start or next_bar[5]<=0 or
                d*(next_bar[4]-entry)<=0 or
                (next_bar[3]>entry+.25*atr if d>0 else next_bar[2]<entry-.25*atr)):
            return dict(state="RETEST_UNCONFIRMED", end=start+step)
        start+=step
        cached=cached[1:]
    state={"direction":direction,"plan":plan,"step":step,"cursor":start,
           "expires_at":expires,"holding_seconds":holding,"state":"PENDING"}
    if policy=="fixed":
        advance(state,cached,expires+holding,historical_complete=True)
        fill=state.get("filled_at")
        price=state.get("exit_price",state.get("last_close"))
        status=state["state"]
        end=state.get("ended_at",state["cursor"])
        if status in ("STOP","TIMEOUT","FINAL_TARGET_TOUCHED") and fill and price:
            return outcome(status,end,fill,entry,original_stop,d,[(1,price)])
        return dict(state=status,end=end,fill=fill)
    cursor=start
    fill = None
    executions=[]
    remainder=1.
    recent=[]
    reached=0
    for bar in cached:
        t,o,h,l,c,v=bar
        if t!=cursor:
            return dict(state="DATA_GAP",end=cursor,fill=fill)
        cursor+=step
        if not fill and cursor>expires:
            return dict(state="EXPIRED",end=expires)
        deadline=fill+holding if fill else None
        if not v:
            if deadline and cursor==deadline:
                return outcome("TIMEOUT",cursor,fill,entry,original_stop,d,executions+[(remainder,c)])
            continue
        stop_touched = l<=stop if d>0 else h>=stop
        if not fill:
            crossed=l<entry if d>0 else h>entry
            if crossed and stop_touched:
                return dict(state="AMBIGUOUS",end=cursor)
            if crossed:
                fill=cursor
            continue
        hits=[]
        for target in targets[reached:]:
            if h>=target if d>0 else l<=target:
                hits.append(target)
            else:
                break
        if stop_touched:
            opening_stop=d*(o-stop)<=0
            if hits and not opening_stop:
                return dict(state="AMBIGUOUS",end=cursor,fill=fill)
            return outcome("STOP",cursor,fill,entry,original_stop,d,executions+[(remainder,o if opening_stop else stop)])
        for target in hits:
            reached+=1
            if policy=="tp1" or reached==len(targets):
                return outcome("TARGET",cursor,fill,entry,original_stop,d,executions+[(remainder,target)])
            if policy=="partial":
                fraction=.5 if reached==1 else .25
                executions.append((fraction,target))
                remainder-=fraction
        if deadline and cursor==deadline:
            return outcome("TIMEOUT",cursor,fill,entry,original_stop,d,executions+[(remainder,c)])
        recent.append(l if d>0 else h)
        if reached:
            if policy=="breakeven":
                stop=entry*(d+FEES[0])/(d-FEES[1])
            elif policy=="atr_trailing":
                stop=d*max(d*stop,d*c-atr)
            elif policy=="structure_trailing" and len(recent)>=3:
                stop=d*max(d*stop,min(d*x for x in recent[-3:])-.1*atr)
    return dict(state="DATA_GAP",end=cursor,fill=fill)


def outcome(state,end,fill,entry,stop,d,parts):
    exit_price=sum(weight*level for weight,level in parts)
    gross=d*(exit_price-entry)/entry
    net=gross-FEES[0]-FEES[1]*exit_price/entry
    return dict(state=state,end=end,fill=fill,gross=gross,net=net,r=net*entry/abs(entry-stop))


def summarize(rows):
    counts=Counter(r["state"] for r in rows)
    valued=[r["net"] for r in rows if "net" in r]
    equity=high=1.
    drawdown=0.
    for ret in valued:
        equity*=1+ret
        high=max(high,equity)
        drawdown=max(drawdown,1-equity/high)
    losses=-sum(x for x in valued if x<0)
    return dict(n=len(rows),entered=sum(bool(x.get("fill")) for x in rows),priced=len(valued),
                states=dict(counts),missed=sum(bool(x.get("missed")) for x in rows),
                expectancy=mean(valued) if valued else None,
                expectation_r=mean([x["r"] for x in rows if "r" in x]) if valued else None,
                net_return=equity-1 if valued else None,max_drawdown=drawdown if valued else None,
                win_rate=sum(x>0 for x in valued)/len(valued) if valued else None,
                profit_factor=sum(x for x in valued if x>0)/losses if losses else None)


def research(series, lo, hi):
    samples=defaultdict(list)
    management=defaultdict(list)
    active={}
    exclusions=Counter()
    for now in range(lo,hi,300):
        frames={tf: source.current(now) for tf,source in series.items()}
        signals=evaluate(frames,now,historical=True)["strategies"]
        if now%900==0:
            signals["TECHNICAL"]=v1(series,now)
        for hours in (6,24):
            signals[f"SWING_V2_HORIZON_{hours}H"]={**signals["SWING_V2"],"holding_seconds":hours*3600}
        for model,signal in signals.items():
            model_ref="1H" if model.startswith("SWING_V2") else SPECS[model][1] if model in SPECS else "15m"
            step={"5m":300,"15m":900,"1H":3600}[model_ref]
            if now%step or "plan" not in signal:
                continue
            frame, slow=frames[model_ref],frames["4H"]
            if not frame or not slow:
                continue
            d=1 if signal["candidate"]=="LONG" else -1
            original=signal["plan"]
            source=series[signal["evaluation_bar"]]
            swing=model.startswith("SWING_V2")
            standard=(21600 if swing else 300 if model=="TECHNICAL" else SPECS[model][3])
            validities=LONG_VALID if swing else SHORT_VALID
            if now+source.step+max(validities)+signal["holding_seconds"]>hi:
                continue
            bars=source.slice(now+source.step,now+source.step+max(validities)+signal["holding_seconds"])
            if not bars:
                continue
            label=signal["candidate"]
            for rule in ENTRIES:
                plan=variant(original,frame,slow,d,rule)
                if not plan:
                    exclusions[model+"|"+rule]+=1
                    continue
                for validity in validities if rule=="original" else (standard,):
                    key=(model,rule,validity)
                    if now<active.get(key,0):
                        continue
                    result=walk(source,signal,plan,now,validity,"fixed",frame["atr"],rule=="confirmed_retest",bars)
                    active[key]=result["end"]
                    if result["state"]=="EXPIRED":
                        interval=[b for b in bars if b[0]<result["end"] and b[5]>0]
                        result["missed"]=missed_direction(frame["close"],interval,d,frame["atr"])
                    for group in ("all",label,regime(frames)):
                        samples["|".join((*key[:2],str(validity),group))].append(result)
            key=(model,"paired")
            if now<active.get(key,0):
                continue
            results={policy:walk(source,signal,original,now,standard,policy,frame["atr"],cached=bars)
                     for policy in POLICIES}
            active[key]=max(r["end"] for r in results.values())
            if all("net" in r for r in results.values()):
                for policy,r in results.items():
                    management[model+"|"+policy].append(r)
            else:
                exclusions[model+"|management_unpriced"]+=1
    return dict(start=lo,end=hi,entry={k:summarize(v) for k,v in samples.items()},
                management={k:summarize(v) for k,v in management.items()},exclusions=dict(exclusions))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--data",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    now=int(datetime.now(timezone.utc).timestamp())
    series={tf:Series(load_history(args.data/f"gold-full-{tf}.ndjson",tf,now),tf) for tf in FRAMES}
    end=min(s.opens[-1]+s.step for s in series.values() if s.tf in ("1m","5m"))
    limits=[int(datetime.fromisoformat(x).replace(tzinfo=timezone.utc).timestamp()) for x in BOUNDARIES]+[end]
    scopes=("development","forward_validation","post_previous_holdout")
    result=dict(instrument=INST,fees=FEES,coverage={k:dict(n=len(v.rows),first=v.opens[0],last=v.opens[-1],
        gaps=sum((b-a)//v.step-1 for a,b in zip(v.opens,v.opens[1:]))) for k,v in series.items()},
        folds={label:research(series,lo,hi) for label,lo,hi in zip(scopes,limits,limits[1:])})
    args.output.write_text(json.dumps(result,indent=2,allow_nan=False))


if __name__=="__main__":
    main()
