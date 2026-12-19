"""Isolated paper evaluation. No order, notification or approval interfaces."""
import bisect
import math
from dataclasses import asdict

from multiagent_team.time_machine_agent import ReplayBracket, funding_cost
from src.trade_policy import ExecutionCosts


def paper_score(row, rate_pct, costs):
    """Target-weighted ranking only. A managed win may exit far before the target."""
    entry, stop, target = (float(row[k]) for k in ("entry_price", "stop_loss_price", "take_profit_price"))
    risk = abs(entry - stop)
    if (not 0 <= rate_pct <= 100 or not all(math.isfinite(p) and p > 0 for p in (entry, stop, target))
            or not (stop < entry < target if row["side"] == "buy" else target < entry < stop)):
        raise ValueError("Invalid paper setup")
    cost = costs.round_trip(entry, stop) * entry
    return rate_pct / 100 * (risk + abs(target - entry)) / (risk + cost)


def outcomes(row, minutes, rates, costs, horizon=360):
    """Return fixed-barrier and managed results for the same complete time window."""
    ts = int(row["signal_timestamp"])
    start = bisect.bisect_left(minutes["t"], ts)
    end = start + horizon
    if minutes["t"][start:end] != list(range(ts, ts + horizon * 60, 60)):
        return "incomplete", None
    stop, target = float(row["stop_loss_price"]), float(row["take_profit_price"])
    sign = 1 if row["side"] == "buy" else -1
    entry = minutes["o"][start]
    if not math.isfinite(entry) or entry <= 0:
        return "invalid", None
    reserve = costs.risk_rate(entry, stop)
    # Market order at the next open, with modeled spread charged in round_trip.
    if not (sign * (entry - stop) > 0 and sign * (target - entry) > 0):
        return "gap_at_entry", None
    bracket = ReplayBracket(entry, stop, target, str(row["is_high_volatility"]).lower() == "true", reserve)
    fixed, fill = "neither", None
    for j in range(start, end):
        op, high, low, close = (minutes[k][j] for k in "ohlc")
        if not 0 < low <= min(op, close) <= max(op, close) <= high or not math.isfinite(high):
            return "invalid", None
        if fixed == "neither":
            stopped = low <= stop if sign > 0 else high >= stop
            hit = high >= target if sign > 0 else low <= target
            if stopped or hit:
                fixed = "ambiguous" if stopped and hit else ("stop_first" if stopped else "target_first")
        if fill is None:
            fill = bracket.step(op, high, low, close)
            last = j
    if fill is None:
        fill = minutes["c"][last]
    funding, _, missing = funding_cost(rates, costs.interval, ts, minutes["t"][last],
                                       minutes["o"], start, sign, step_seconds=60)
    if missing:
        return fixed, None
    net = sign * (fill - entry) / entry - costs.round_trip(entry, fill) - funding
    return fixed, net / (bracket.risk / entry + reserve)


def observe(state, candidates, machine, now):
    """Compare two paper picks on identical scans. Never mutate the live candidates."""
    pending = state.setdefault("pending", [])
    counts = state.setdefault("results", {"completed": 0, "missing": 0, "changed": 0,
                                         "ev_losses": 0, "rank_losses": 0,
                                         "ev_total_r": 0.0, "rank_total_r": 0.0})
    audit = state.setdefault("audit", {"reviewed": 0, "target_first": 0, "positive": 0,
                                       "negative": 0, "unresolved": 0})
    keep = []
    for group in pending:
        picks = group["picks"]
        entered = picks[0]["signal_timestamp"]
        if now < entered + 6 * 3600:
            keep.append(group)
            continue
        for pick in picks:
            if "net" in pick:
                continue
            costs = ExecutionCosts(**pick["costs"])
            minutes, rates = machine.paper_inputs(pick["symbol"], costs.interval)
            if minutes:
                fixed, net = outcomes(pick, minutes, rates, costs)
                if net is not None and math.isfinite(net):
                    pick["net"] = net
                    audit["reviewed"] += 1
                    audit["target_first"] += int(fixed == "target_first")
                    audit["positive"] += int(net > 0)
                    audit["negative"] += int(net < 0)

        if "ev" in group and not group.get("settled"):
            pair = {key: picks[group[key]] for key in ("ev", "rank")}
            if all("net" in pick for pick in pair.values()):
                group["settled"] = True
                counts["completed"] += 1
                counts["changed"] += int(group["ev"] != group["rank"])
                for name, pick in pair.items():
                    counts[name + "_losses"] += int(pick["net"] < 0)
                    counts[name + "_total_r"] = round(counts[name + "_total_r"] + pick["net"], 6)
            elif now >= entered + 48 * 3600:
                counts["missing"] += 1
        unresolved = sum("net" not in pick for pick in picks)
        if now >= entered + 48 * 3600:
            audit["unresolved"] += unresolved
        elif unresolved:
            keep.append(group)
    state["pending"] = keep

    # Freeze the first comparison per closed candle, using the next unseen minute.
    closed = now // 900 * 900
    if state.get("last_close", 0) < closed:
        choices = []
        for candidate in candidates:
            result = candidate.get("time_machine", {})
            if (candidate.get("signal_timestamp") != closed or result.get("passed") is not False
                    or result.get("verdict") not in ("REJECTED", "INSUFFICIENT_SAMPLE", "NEGATIVE_EDGE", "RECENT_LOSS_STREAK")
                    or not result.get("sample_size") or result.get("missing_funding")):
                continue
            costs = ExecutionCosts(1.0, result["taker_rate"], result["funding_interval_s"],
                                   result["spread_bps"] / 10000, result["slippage_bps"] / 10000)
            score = paper_score(candidate, result["win_rate_pct"], costs)
            pick = {key: candidate[key] for key in ("symbol", "side", "stop_loss_price", "take_profit_price")}
            pick.update(signal_timestamp=(now // 60 + 1) * 60, costs=asdict(costs),
                        is_high_volatility=bool(candidate.get("is_high_volatility")),
                        ev=result["expected_value_r"], rank=score)
            choices.append(pick)
        if choices:
            state["last_close"] = closed
            group = {"picks": choices}
            if len({pick["symbol"] for pick in choices}) >= 2:
                for key in ("ev", "rank"):
                    group[key] = min(range(len(choices)), key=lambda i: (-choices[i][key], choices[i]["symbol"]))
            keep.append(group)
    return {**counts, **audit, "pending": sum("net" not in p for g in keep for p in g["picks"])}
