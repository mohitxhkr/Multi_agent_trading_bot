"""Entry diagnostics. Quality ranks proposals, never authorizes or increases size."""
import math
import time
from statistics import median

from src.trade_policy import execution_costs


def price_action(data, side, strategy, symbol, *, scalp=False, sideways=False):
    """Confirm a break on closed 5m candles. Keep range rejections distinct."""
    name = str(strategy or "").upper()
    breakout = "BREAKOUT" in name or "BREAKDOWN" in name
    if sideways or not (breakout or scalp or "IMPULSE" in name or "MOMENTUM" in name):
        return None
    if not data:
        return "MISSING_CONFIRMATION"
    try:
        bars = [[float(v) for v in data[k][-13:]] for k in "tohlcv"]
        if any(len(a) != 13 or not all(map(math.isfinite, a)) for a in bars):
            return "INVALID_CONFIRMATION"
        t, o, h, l, c, v = bars
        if t[-1] % 300 or not 0 <= time.time() - (t[-1]+300) < 300:
            return "STALE_CONFIRMATION"
        if any(y-x != 300 for x,y in zip(t,t[1:])) or any(
                not (0 < low <= min(op,cl) <= max(op,cl) <= high and vol >= 0)
                for op,high,low,cl,vol in zip(o,h,l,c,v)):
            return "INVALID_CONFIRMATION"
        sign = 1 if side == "buy" else -1
        edges = h if sign == 1 else [-x for x in l]
        level = max(edges[:-3])
        close = sign*c[-1]
        if breakout and max(edges[-3:]) > level and close <= level and close < sign*o[-1]:
            return "FAILED_BREAKOUT"
        span = h[-1]-l[-1]
        typical = median(x-y for x,y in zip(h[:-1], l[:-1]))
        if min(span,typical,v[-1]) <= 0:
            return "INVALID_CONFIRMATION"
        # Asset-specific expansion and participation thresholds from SC29.
        from paper_scalp.worker import PROFILES
        volume, expansion = PROFILES[symbol][:2]
        fade = (edges[-1]-close)/span
        extended = sign*(c[-1]-c[-4]) >= expansion*typical
        climax = span >= expansion*typical and v[-1] >= volume*median(v[:-1])
        # A short impulse already closes in the lower 35% of its bar.
        # Detect fading continuation inside that band without vetoing a clean expansion.
        previous = sign*(c[-2]-c[-3])
        weakening = 0 < sign*(c[-1]-c[-2]) < previous/2
        if (fade >= .5 and (extended or climax)) or (
                extended and climax and weakening and fade >= .25):
            return "MOMENTUM_EXHAUSTED"
        return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return "INVALID_CONFIRMATION"


def learned_edge(trade, records, now):
    """Recent settled results only. Never pool symbols, directions or strategies."""
    strategy = trade.get("strategy_id") or trade.get("strategy") or trade.get("strategy_name")
    values = {}
    if strategy and isinstance(records, (list, tuple)):
        for row in reversed(records):
            if not isinstance(row, dict) or row.get("symbol") != trade["symbol"]:
                continue
            if str(row.get("side")).lower() != trade["side"] or row.get("strategy") != strategy:
                continue
            try:
                end, net = float(row["exit_timestamp"]), float(row["net_r"])
                if row.get("trade_id") and 0 <= now-end <= 30*86400 and math.isfinite(net):
                    values.setdefault(row["trade_id"], max(-2, min(2, net)))
            except (KeyError, TypeError, ValueError):
                continue
            if len(values) == 40:
                break
    n = len(values)
    return n, sum(values.values()) / (n+12) if n >= 5 else 0.0


def net_reward(trade, *, scalp=False, spread=None, product=None):
    """Conservative modeled net winner / absolute net loser, before funding."""
    s = trade["symbol"]
    entry, stop, target = (float(trade[k]) for k in ("entry_price","stop_loss_price","take_profit_price"))
    sign = 1 if trade["side"] == "buy" else -1
    if (trade["side"] not in ("buy", "sell") or sign*(entry-stop) <= 0
            or not all(math.isfinite(x) and x > 0 for x in (entry,stop,target))):
        raise ValueError("Invalid bracket")
    costs = execution_costs(s, trade.get("spread_pct") if spread is None else spread, product)
    reserve = float(trade.get("risk_cost_rate") or 0)
    if not math.isfinite(reserve) or reserve < 0:
        raise ValueError("Invalid cost reserve")
    opening = closing = max(costs.leg, reserve/2)
    if scalp:
        from paper_scalp.worker import MAKER, PROFILES
        closing = costs.taker*1.18 + PROFILES[s][3] + costs.spread/2
        opening = closing if trade.get("parent") or trade.get("marketable_limit") else MAKER
    loss = abs(entry-stop) + opening*entry + closing*stop
    reward = sign*(target-entry) - opening*entry - closing*target
    return reward/loss


def quality(trade, history, records=(), *, scalp=False, spread=None, product=None):
    rr = net_reward(trade, scalp=scalp, spread=spread, product=product)
    n, edge = learned_edge(trade, records, time.time())
    # A rank, not a probability. Weak evidence cannot add points.
    raw = trade.get("score")
    if scalp:
        # Score the close in the direction of the signal.
        location = trade.get("close_location")
        raw = None if location is None else 100*(float(location) if trade["side"]=="buy" else 1-float(location))
    if raw is None:
        return dict(rank=None, net_rr=round(rr,4), learned_n=n, learned_ev_r=round(edge,4),
                    history_n=history.get("sample_size",0))
    evidence = float(history.get("shrunk_ev_r") or 0)
    if not all(math.isfinite(x) for x in (float(raw), evidence, rr)):
        raise ValueError("Non-finite quality inputs")
    base = min(100, max(0, float(raw)))
    entry = float(trade["entry_price"])
    gross = abs(float(trade["take_profit_price"]) - entry)/abs(float(trade["stop_loss_price"]) - entry)
    if gross <= 0:
        raise ValueError("Invalid target")
    penalty = 20*max(0, 1-rr/gross)
    rank = base - penalty + 10*max(-1,min(1,edge)) + 5*max(-1,min(1,evidence))
    return dict(rank=round(max(0,min(100,rank)),2), net_rr=round(rr,4),
                learned_n=n, learned_ev_r=round(edge,4), history_n=history.get("sample_size",0))
