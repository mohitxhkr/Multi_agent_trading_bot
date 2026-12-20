"""Public market data only. Frozen 29-minute simulation from 0178cb7."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone,timedelta
from pathlib import Path
from urllib.request import urlopen
import json
import math
import os
import time

FOLDER=Path(os.environ.get("PAPER_DATA_DIR","./paper-data"))
DAY=86400
COUNT=30*DAY//300
TAKER=.00059
MAKER=.000236
TICK={"BTCUSD":.5,"ETHUSD":.05}
IST=timezone(timedelta(hours=5,minutes=30))


def metrics(trades):
    values = [t["net_r"] for t in trades]
    gains, losses = sum(v for v in values if v > 0), -sum(v for v in values if v < 0)
    equity = peak = drawdown = 0.0
    for v in values:
        equity += v
        peak = max(peak, equity)
        drawdown = max(drawdown, peak-equity)
    return dict(trades=len(values), win_rate_pct=round(100*sum(v > 0 for v in values)/len(values), 2) if values else None,
                net_r=round(sum(values), 4), ev_r=round(sum(values)/len(values), 4) if values else None,
                profit_factor=round(gains/losses, 4) if losses else None, max_drawdown_r=round(drawdown, 4))


def stats(rows):
    return dict(metrics(rows), stress_r=round(sum(t["stress_r"] for t in rows),4))


def through(symbol,price,sign,print_price):
    return sign*(price-print_price) >= max(TICK[symbol],price*.0001)


def validate_prices(data):
    for o,h,l,c,v in zip(*(data[k] for k in "ohlcv")):
        if (not all(map(math.isfinite, (o,h,l,c,v))) or l <= 0 or v < 0
                or h < max(o,c) or l > min(o,c)):
            raise ValueError("Malformed OHLCV")


def public(path):
    with urlopen("https://api.india.delta.exchange/v2/"+path, timeout=8) as response:
        data=json.load(response)
    if not data["success"]:
        raise ValueError("Public data unavailable")
    return data["result"]


def market(symbol):
    book=public("l2orderbook/"+symbol+"?depth=10")
    tape=public("trades/"+symbol)
    bid,ask=float(book["buy"][0]["price"]),float(book["sell"][0]["price"])
    now=time.time()
    if not (0<bid<ask and abs(now-book["last_updated_at"]/1e6)<10 and tape
            and abs(now-max(x["timestamp"] for x in tape)/1e6)<30):
        raise ValueError("Stale or crossed market")
    return dict(bid=bid,ask=ask,asof=book["last_updated_at"],prints=len(tape)),tape


def utc(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()


def record(folder,symbol,event,**details):
    if event in ("connected","signal","closed","gap","daily","missed","preflight_error"):
        print(json.dumps(dict(symbol=symbol,event=event,**details)),flush=True)
    with (folder/(symbol+".jsonl")).open("a",encoding="utf8") as f:
        f.write(json.dumps(dict(at=utc(time.time()),event=event,**details),allow_nan=False)+"\n")


def save(path,value):
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value,indent=2,allow_nan=False),encoding="utf8")
    tmp.replace(path)


PROFILES={"BTCUSD":(1.6,1.45,.18,.0003,.0025),
          "ETHUSD":(1.9,1.6,.25,.0005,.0035)}


def detect(bars,symbol):
    # Final bar is closed. All reference levels exclude the signal bar.
    if len(bars)!=37 or any(x["v"]<=0 for x in bars):
        return []
    b=bars[-1]
    prev=bars[:-1]
    atr=sum(x["h"]-x["l"] for x in prev)/36
    span=b["h"]-b["l"]
    if min(atr,span)<=0:
        return []
    loc=(b["c"]-b["l"])/span
    rv=36*b["v"]/sum(x["v"] for x in prev)
    volume,expansion,*_=PROFILES[symbol]
    fast=rv>=volume and span>=expansion*atr
    path=sum(abs(y["c"]-x["c"]) for x,y in zip(prev,prev[1:]))
    trend=(prev[-1]["c"]-prev[0]["c"])/path if path else 0
    sideways=abs(trend)<.18
    high=max(x["h"] for x in prev)
    low=min(x["l"] for x in prev)
    out=[]
    def add(name,side):
        out.append(dict(kind=name,sign=side,anchor=b["c"],atr=atr,sideways=sideways,
                        volume_ratio=rv,expansion=span/atr,close_location=loc,signal=b["end"]))
    # High participation alone, used as a control.
    if fast and b["c"]<b["o"]:
        add("raw_short",-1)
    if sideways and b["h"]>high and b["c"]<high and b["c"]<b["o"]:
        if rv>=1.1 and loc<.4 and (b["h"]-b["o"])>=.25*span:
            if symbol=="BTCUSD" or b["c"]<prev[-1]["c"]:
                add("range_short",-1)
    if fast:
        if sideways and b["h"]>=high and loc<.65 and b["c"]<high:
            add("fast_rejection",-1)
        if b["c"]<b["o"] and loc<.35 and trend<.1:
            add("fast_follow",-1)
            if not sideways:
                add("trend_short",-1)
                add("regime_short",-1)
        if sideways and b["h"]>high>b["c"] and loc<.35 and b["c"]<b["o"]:
            add("fast_sweep",-1)
        if b["c"]<low-.1*atr and loc<=.2 and trend<.1 and b["o"]>b["c"]:
            add("fast_break",-1)
        if b["c"]>high+.1*atr and loc>=.8 and trend>-.1 and b["o"]<b["c"]:
            add("fast_long",1)
    reversal="range_short" if symbol=="BTCUSD" else "fast_rejection"
    if sideways and any(s["kind"]==reversal for s in out):
        add("regime_short",-1)
    # Mirror the short continuation and each asset's range rejection.
    if not sideways and fast and b["c"]>b["o"] and loc>.65 and trend>-.1:
        add("regime_long",1)
    if sideways and b["c"]>low and (
            (symbol=="BTCUSD" and b["l"]<low and b["c"]>b["o"]
             and rv>=1.1 and loc>.6 and b["o"]-b["l"]>=.25*span)
            or (symbol=="ETHUSD" and fast and b["l"]<=low and loc>.35)):
        add("regime_long",1)
    return out


def scalp_signal(bars,symbol):
    matches = [s for s in detect(bars,symbol) if s["kind"] in ("regime_short","regime_long")]
    return matches[0] if len(matches)==1 else None


def delayed_limit(symbol,s,close,volume):
    sign=s["sign"]
    if volume<=0 or sign*(close-s["anchor"]) < -.35*s["atr"]:
        return None
    retrace=.10 if symbol=="BTCUSD" else .15
    tick=TICK[symbol]
    return sign*math.floor((sign*close-retrace*s["atr"])/tick)*tick


def distances(symbol,s,entry):
    tick=TICK[symbol]
    floor=PROFILES[symbol][4]
    risk=max(floor*entry,1.25*s["atr"])
    risk=math.ceil(risk/tick)*tick
    range_target=s["kind"]=="range_short" or (
        s["kind"]=="regime_short" and s["sideways"] and symbol=="BTCUSD")
    reward=1.25 if "sweep" in s["kind"] or range_target else 1.6
    target=math.ceil(reward*risk/tick)*tick
    return risk,target


def manage(d,symbol,s,passive,entry,first,*,demo_rr=False):
    """Score only known bars. None means a filled trade is still pending."""
    sign=s["sign"]
    slip=PROFILES[symbol][3]
    risk,target=distances(symbol,s,entry)
    if demo_rr:
        target=2*risk
    last=first+28
    for j in range(first,min(len(d["t"]),last+1)):
        op=sign*(d["o"][j]-entry)
        lo,hi=sorted(sign*(d[k][j]-entry) for k in "hl")
        if lo<=-risk:
            move,why=min(op,-risk),"stop"
        elif hi>=target and (j>first or not passive):
            move,why=target,"target"
        elif j==last:
            move,why=sign*(d["c"][j]-entry),"timeout"
        else:
            continue
        price=entry+sign*move
        start=d["t"][first]
        end=d["t"][j]+60
        funding=(end//28800-start//28800)*.0001*entry
        cost=(MAKER if passive else TAKER+slip)*entry+slip*price+funding
        net=(move-cost)/risk
        return dict(s,entry=start,exit=end,reason=why,net_r=net,
                    normal_r=net-TAKER*price/risk,stress_r=net-.0002*(entry+price)/risk,
                    cost_r=cost/risk,gross_r=move/risk)


def summary(rows):
    return dict(stats(rows),standard_r=round(sum(x["normal_r"] for x in rows),4),
                gross_r=round(sum(x["gross_r"] for x in rows),4),
                wins=sum(x["net_r"]>0 for x in rows),
                max_minutes=max(((t["exit"]-t["entry"])//60 for t in rows),default=None))


def candles(symbol,start,end):
    raw=public(f"history/candles?resolution=1m&symbol={symbol}&start={start}&end={end-1}")
    raw=sorted(raw,key=lambda b:b["time"])
    d={k:[x[field] for x in raw] for k,field in zip("tohlcv",("time","open","high","low","close","volume"))}
    if d["t"]!=list(range(start,end,60)):
        raise ValueError("Incomplete minute candles")
    validate_prices(d)
    return d


def signal(symbol,end):
    d=candles(symbol,end-37*300,end)
    bars=[dict(o=d["o"][i],h=max(d["h"][i:i+5]),l=min(d["l"][i:i+5]),
               c=d["c"][i+4],v=sum(d["v"][i:i+5]),end=d["t"][i]+300)
          for i in range(0,185,5)]
    if any(b["v"]<=0 for b in bars):
        return "inactive"
    return scalp_signal(bars,symbol)


def inspect_tape(symbol,p,tape,now):
    """Require a buyer-initiated trade beyond the limit, never a quote touch."""
    if not tape or now-p["seen"]>12:
        return "gap"
    stamps=[int(t["timestamp"]//1000000) for t in tape]
    if min(stamps)>p["cursor"] or max(stamps)>now+2:
        return "gap"
    # Seconds can have many trades. Require overlap with an earlier second
    # on full pages to avoid silently dropping prints at a page boundary.
    if len(tape)>=50 and min(stamps)==p["cursor"]:
        return "gap"
    p["seen"]=now
    for t in sorted(tape,key=lambda x:x["timestamp"]):
        at=t["timestamp"]//1000000
        if t["symbol"]!=symbol or not math.isfinite(float(t["price"])) or float(t["price"])<=0:
            return "gap"
        if not p["after"]<=at<p["expiry"]:
            continue
        if (t["buyer_role"]=="taker" and t["size"]>=2
                and through(symbol,p["price"],-1,float(t["price"]))):
            p.update(filled=at,minute=at//60*60,print_price=float(t["price"]),size=t["size"])
            return "filled"
    p["cursor"]=max(p["cursor"],max(stamps))
    return "expired" if now>=p["expiry"]+3 else "waiting"


def wait_until(at,beat):
    while time.time()<at:
        beat()
        time.sleep(max(.05,min(45,at-time.time())))


def submit(symbol,s,beat):
    end=s["signal"]
    wait_until(end+62,beat)
    d=candles(symbol,end,end+60)
    price=delayed_limit(symbol,s,d["c"][0],d["v"][0])
    if price is None:
        return "invalidated",None
    quote,tape=market(symbol)
    now=time.time()
    if now>end+75:
        return "late",None
    if quote["bid"]>=price:
        return "marketable",None
    p=dict(signal=end,price=price,after=int(now)+1,expiry=end+300,seen=now,
           cursor=max(x["timestamp"]//1000000 for x in tape))
    record(FOLDER,symbol,"limit",order=p,quote=quote)
    while True:
        time.sleep(1)
        tape=public("trades/"+symbol)
        status=inspect_tape(symbol,p,tape,time.time())
        if status!="waiting":
            return status,p
        if time.time()-p.get("beat",0)>30:
            beat()
            p["beat"]=time.time()


def check_position(symbol,s,p):
    start=p["minute"]
    end=min(start+29*60,int(time.time()-3)//60*60)
    if end<=start:
        return None
    d=candles(symbol,start,end)
    if d["v"][0]<2 or not through(symbol,p["price"],-1,d["h"][0]):
        raise ValueError("Fill not corroborated by minute candle")
    return manage(d,symbol,s,True,p["price"],0)


def report(rows,start,counts,done):
    total=summary(rows)
    blocks=[summary([t for t in rows if start+i*10*DAY<=t["signal"]<start+(i+1)*10*DAY])
            for i in range(3)]
    passed=(done and not counts["missed"] and not counts["gap"] and total["trades"]>=30
            and (total["profit_factor"] or 0)>=1.1
            and all(b["trades"]>=5 and b["stress_r"]>0 for b in blocks))
    return dict(total=total,ten_day_blocks=blocks,passes=passed)


def daily(rows,start,until):
    day=datetime.fromtimestamp(start,IST).date()
    result={}
    while day<=datetime.fromtimestamp(until,IST).date():
        result[str(day)]=summary([t for t in rows if datetime.fromtimestamp(t["exit"],IST).date()==day])
        day+=timedelta(days=1)
    return result


def restore(path,start):
    if not path.exists():
        return Counter(),[],start,None,None
    state=json.loads(path.read_text())
    if state["start"]!=start:
        raise ValueError("Different run on this disk")
    counts=Counter(state["counts"])
    if state["pending"]:
        counts["gap"]+=1
    return counts,state["rows"],state["cursor"],state["active"],state["reported"]


def worker(symbol,start):
    path=FOLDER/(symbol+".json")
    counts,rows,next_close,active,reported=restore(path,start)
    last=start+(COUNT-1)*300
    done=False
    pending=False
    def beat():
        nonlocal reported
        now=time.time()
        days=daily(rows,start,min(last+34*60,now))
        for date,metrics_today in days.items():
            if (reported is None or date>reported) and (done or date<str(datetime.fromtimestamp(now,IST).date())):
                if active and str(datetime.fromtimestamp(active[1]["minute"],IST).date())<=date:
                    continue
                record(FOLDER,symbol,"daily",date_ist=date,summary=metrics_today)
                reported=date
        save(path,dict(heartbeat=utc(now),done=done,start=start,cursor=next_close,
             pending=pending,reported=reported,rows=rows,daily_ist=days,
             next_close=utc(next_close) if next_close<=last else None,counts=counts,
             active=active,**report(rows,start,counts,done)))
    try:
        q,_=market(symbol)
        record(FOLDER,symbol,"connected",quote=q)
    except Exception as exc:
        record(FOLDER,symbol,"preflight_error",error=str(exc))
    while next_close<=last or active:
        beat()
        if active:
            s,p=active
            wait_until(min(next_close+4 if next_close<=last else float("inf"),
                           (int(time.time()-3)//60+1)*60+4),beat)
            try:
                trade=check_position(symbol,s,p)
                if trade:
                    rows.append(trade)
                    record(FOLDER,symbol,"closed",trade=trade)
                    counts[trade["reason"]]+=1
                    active=None
            except Exception as exc:
                record(FOLDER,symbol,"exit_data_error",error=str(exc))
                if time.time()>p["minute"]+32*60:
                    counts["gap"]+=1
                    active=None
            if next_close>last or time.time()<next_close+3:
                continue
        else:
            wait_until(next_close+4,beat)
        end=next_close
        next_close+=300
        if time.time()>end+25:
            counts["missed"]+=1
            record(FOLDER,symbol,"missed",signal=end)
            continue
        if active:
            counts["busy"]+=1
            continue
        try:
            s=signal(symbol,end)
            # The standalone frozen experiment models buyer-initiated fills only.
            if isinstance(s,dict) and s["sign"] != -1:
                s=None
            if time.time()>end+25:
                raise ValueError("Signal data late")
            counts["scans"]+=1
            if not isinstance(s,dict):
                counts[s or "no_signal"]+=1
                record(FOLDER,symbol,"scan",signal=end,status=s or "no_signal")
                continue
            record(FOLDER,symbol,"signal",setup=s)
            pending=True
            beat()
            status,p=submit(symbol,s,beat)
            counts[status]+=1
            record(FOLDER,symbol,status,signal=end,order=p)
            if status=="filled":
                active=(s,p)
            elif status=="late":
                counts["gap"]+=1
        except Exception as exc:
            counts["gap"]+=1
            record(FOLDER,symbol,"gap",signal=end,error=str(exc))
        finally:
            pending=False
    done=True
    beat()


def main():
    FOLDER.mkdir(parents=True,exist_ok=True)
    run=FOLDER/"run.json"
    if run.exists():
        meta=json.loads(run.read_text())
        if meta["status"]=="finished":
            return
    else:
        start=(int(time.time()+10)//300+1)*300
        meta=dict(start=start,first=utc(start),last=utc(start+(COUNT-1)*300),
                  model="regime_short_delayed",quantity=1,status="running")
        save(run,meta)
    with ThreadPoolExecutor(2) as pool:
        jobs=[pool.submit(worker,s,meta["start"]) for s in TICK]
        for job in jobs:
            job.result()
    passed=all(json.loads((FOLDER/(s+".json")).read_text())["passes"] for s in TICK)
    save(run,dict(meta,status="finished",both_pass=passed))
    print("Paper test finished. Review the results and suspend any hosted worker.",flush=True)


if __name__=="__main__":
    main()
    # Avoid a continuous restart loop on background worker platforms.
    while os.environ.get("RENDER")=="true":
        time.sleep(3600)
