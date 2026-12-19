"""Public closed candles for Telegram only. No exchange credentials or gate decisions."""
import logging
import threading
import time
from functools import lru_cache

from paper_scalp.worker import candles, public, validate_prices, metrics
from paper_scalp.history import replay
from src.config import ENTRY_SYMBOLS

DAY = 86400
log = logging.getLogger(__name__)
_snapshots = {}


def regular_feed(symbol, end, step, count):
    data = {k: [] for k in "tohlcv"}
    res = {900:"15m", 3600:"1h"}[step]
    for start in range(end-count*step, end, 2000*step):
        stop = min(end, start+2000*step)
        rows = public(f"history/candles?resolution={res}&symbol={symbol}&start={start}&end={stop-1}")
        rows.sort(key=lambda row: row["time"])
        if [row["time"] for row in rows] != list(range(start, stop, step)):
            raise ValueError("Incomplete historical feed")
        for k, field in zip(data, ("time","open","high","low","close","volume")):
            data[k].extend(row[field] for row in rows)
        time.sleep(.25)
    validate_prices(data)
    return data


def snapshot(symbol, scalp, end):
    if not scalp:
        return (regular_feed(symbol,end,900,180*96+400),
                regular_feed(symbol,end,3600,180*24+200))
    # A single replay preserves pending trade and cooldown state across API pages.
    data = {k: [] for k in "tohlcv"}
    for start in range(end-180*DAY-185*60, end, 2000*60):
        part = candles(symbol,start,min(end,start+2000*60))
        for k in data:
            data[k].extend(part[k])
        time.sleep(.35)
    return [(r["entry"],r["normal_r"],r["sideways"]) for r in replay(symbol,data)]


def warm():
    while True:
        end = int(time.time())//DAY*DAY
        for scalp in (False,True):
            for symbol in ENTRY_SYMBOLS:
                key = (symbol,scalp)
                if _snapshots.get(key,(None,))[0] == end:
                    continue
                try:
                    _snapshots[key] = (end,snapshot(symbol,scalp,end))
                except Exception as exc:
                    log.warning("History unavailable %s scalp=%s (%s)",symbol,scalp,type(exc).__name__)
        time.sleep(900)


def ready():
    return {symbol+("_scalp" if scalp else "_regular"): stamp
            for (symbol,scalp),(stamp,_) in _snapshots.copy().items()}


def start():
    threading.Thread(target=warm,daemon=True,name="advisory-history").start()


def summarize(observations,end):
    from multiagent_team.monte_carlo import simulate_sequences
    windows = {}
    for days in (90,180):
        values = [r for stamp,r in observations if end-days*DAY <= stamp < end]
        stats = metrics([{"net_r":r} for r in values])
        stats["mc"] = simulate_sequences(values,risk_fraction=.01,drawdown_limit=.1,
                                         ruin_loss=.5,seed=29,minimum=12)
        windows[days] = stats
    return windows


@lru_cache(maxsize=32)
def report(symbol,scalp,end,sideways,strategy,side,entry,sl,tp):
    stamp,data = _snapshots[symbol,scalp]
    if stamp != end:
        raise ValueError("History changed")
    if scalp:
        observations = [(t,r) for t,r,regime in data if regime == sideways]
    else:
        from multiagent_team.time_machine_agent import TimeMachineAgent
        setup = dict(symbol=symbol,strategy_name=strategy,side=side,entry_price=entry,
                     stop_loss_price=sl,take_profit_price=tp)
        observations = TimeMachineAgent().simulate_setup(setup,*data,advisory_end=end)["observations"]
    return summarize(observations,end)


def section(trade,scalp=False):
    heading = "<b>90/180 days · advisory only</b>"
    try:
        symbol = trade["symbol"]
        end,_ = _snapshots[symbol,scalp]
        signal = trade.get("market_signal") or trade
        windows = report(symbol,scalp,end,trade.get("sideways"),
                         trade.get("strategy") or trade.get("strategy_name"),trade["side"],
                         signal["entry_price"],signal["stop_loss_price"],signal["take_profit_price"])
        model = "SC29 base" if scalp else "15m strategy proxy"
        lines = [heading, f"{model} · standard costs · {time.strftime('%Y-%m-%d',time.gmtime(end))} UTC"]
        simulations = ["","<b>Monte Carlo</b> · 1% risk per trade"]
        for days,s in windows.items():
            n = s["trades"]
            text = f"{days}d · {n} trades"
            if n:
                text += f" · {s['win_rate_pct']:.1f}% wins\nEV {s['ev_r']:+.2f}R"
                if s["profit_factor"] is not None:
                    text += f" · PF {s['profit_factor']:.2f}"
                text += f" · drawdown {s['max_drawdown_r']:.1f}R"
            lines.append(text)
            mc = s["mc"]
            if mc["simulations"]:
                simulations.extend([
                    f"{days}d · {mc['simulations']} paths · profit {mc['probability_profit']:.1%}",
                    f"Median {mc['median_final_equity']-1:+.1%} · 5th percentile {mc['final_equity']['p5']-1:+.1%}",
                    f"DD &gt;10% {mc['probability_drawdown_exceeded']:.1%} · ruin {mc['risk_of_ruin']:.1%}"])
            else:
                simulations.append(f"{days}d · "+("fewer than 12 trades" if n<12 else "unavailable"))
        return "\n".join(lines+simulations+["<i>Ruin = equity falls 50% from start.</i>"])+"\n"
    except KeyError:
        return heading+" · Monte Carlo / history unavailable or loading\n"
    except Exception:
        log.exception("Advisory report unavailable")
        return heading+" · Monte Carlo / history unavailable\n"
