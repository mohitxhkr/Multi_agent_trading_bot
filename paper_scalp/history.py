"""SC29 historical filter, conditional on the asset and the actual five-minute regime."""
from functools import lru_cache
import math
from statistics import mean, stdev

from .worker import TICK, candles, delayed_limit, scalp_signal, manage, through, metrics, validate_prices

MIN_SAMPLE = 12
WINDOW = 400*15  # minutes, equivalent to 400 15m candles


def replay(symbol, data):
    """Approximate a passive fill from a trade-through after one minute for approval."""
    validate_prices(data)
    t = data["t"]
    if not t or t[0]%300 or t!=list(range(t[0],t[-1]+60,60)):
        raise ValueError("Missing or misaligned minutes")
    bars, rows = [], []
    busy_until = 0
    for i in range(5,len(t)-4,5):
        end = t[i]
        bars.append(dict(o=data["o"][i-5],c=data["c"][i-1],h=max(data["h"][i-5:i]),
                         l=min(data["l"][i-5:i]),v=sum(data["v"][i-5:i]),end=end))
        if len(bars)<37 or end<busy_until:
            continue
        setup = scalp_signal(bars[-37:],symbol)
        if setup is None:
            continue
        price = delayed_limit(symbol,setup,data["c"][i],data["v"][i])
        if price is None or setup["sign"]*(data["c"][i+1]-price)<=0:
            continue
        for j in range(i+2,i+5):
            if data["v"][j]>=2 and through(symbol,price,setup["sign"],data["l" if setup["sign"]==1 else "h"][j]):
                row = manage(data,symbol,setup,True,price,j,demo_rr=True)
                if row is None:
                    return rows
                rows.append(row)
                busy_until = max(t[j]+1800,row["exit"])
                break
    return rows


def assess(rows):
    # Standard costs for reporting. Even under a waived close fee the mean
    # must be clearly negative to veto. This is a heuristic, not a forecast.
    waived = [r["net_r"] for r in rows]
    standard = [r["normal_r"] for r in rows]
    if not all(math.isfinite(x) for x in waived+standard):
        raise ValueError("Invalid historical outcomes")
    n = len(rows)
    upper = mean(waived)+2*stdev(waived)/math.sqrt(n) if n>=MIN_SAMPLE else None
    # Match the regular model's loss-streak protection, using only the latest
    # completed outcomes of the same setup rather than any distant streak.
    streak = n>=5 and all(x<0 for x in waived[-5:])
    negative = streak or (upper is not None and upper<0)
    status = ("RECENT_LOSS_STREAK" if streak else "INSUFFICIENT_DATA" if upper is None else "NEGATIVE_EDGE" if negative
              else "CAUTION" if mean(standard)<=0 else "POSITIVE_SAMPLE")
    stats = metrics([dict(net_r=x) for x in standard])
    # Shrink towards zero for ranking only. Preserve measured EV and the existing veto.
    adjusted = sum(standard)/(n+MIN_SAMPLE) if n else None
    if n < MIN_SAMPLE and adjusted is not None:
        adjusted = min(0.0, adjusted)
    return dict(passed=not negative,status=status,sample_size=n,win_rate_pct=stats["win_rate_pct"],
                shrunk_ev_r=round(adjusted,5) if adjusted is not None else None,
                sample_weight=round(n/(n+MIN_SAMPLE),4),
                expected_value_r=stats["ev_r"],profit_factor=stats["profit_factor"],
                waived_ev_r=mean(waived) if waived else None,upper_r=upper)


@lru_cache(maxsize=4)
def evidence(symbol,end,sideways,side="sell"):
    if symbol not in TICK or end%300:
        raise ValueError("Invalid demo history request")
    data = {k:[] for k in "tohlcv"}
    for start in range(end-WINDOW*60,end,2000*60):
        part = candles(symbol,start,min(end,start+2000*60))
        for k in data:
            data[k].extend(part[k])
    return assess([r for r in replay(symbol,data) if r["sideways"]==sideways and r["sign"]==(1 if side=="buy" else -1)])
