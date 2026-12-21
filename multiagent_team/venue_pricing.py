"""Keep historical signal prices and demo execution prices on their own venues."""

import math
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from multiagent_team.data_validator import normalize_quote
from multiagent_team.strategy_agent import get_asset_config
from src.config import system_config
from src.entry_book import venue_depth
from src.trade_policy import DEFAULT_REWARD_RISK, execution_costs


def align_bracket(plan, product, min_rr):
    """Round on the destination tick grid before measuring risk or reward."""
    tick = Decimal(str(product["tick_size"]))
    if not tick.is_finite() or tick <= 0:
        raise ValueError("Invalid product tick")
    buy = plan["side"] == "buy"
    rounding = ROUND_CEILING if buy else ROUND_FLOOR

    def aligned(price):
        return float((Decimal(str(price)) / tick).to_integral_value(rounding=rounding) * tick)

    entry = float(plan["entry_price"])
    stop = aligned(plan["stop_loss_price"])
    target = aligned(plan["take_profit_price"])
    if (plan["side"] in ("buy", "sell") and plan.get("planned_rr_ratio") == DEFAULT_REWARD_RISK
            and min_rr <= DEFAULT_REWARD_RISK
            and (stop < entry < target if buy else target < entry < stop)):
        # Recalculate after rounding the stop so rounding cannot enlarge a 2R target.
        entry_decimal, stop_decimal = Decimal(str(entry)), Decimal(str(stop))
        target = aligned(entry_decimal + (1 if buy else -1) * Decimal(str(DEFAULT_REWARD_RISK))
                         * abs(entry_decimal - stop_decimal))
    if (plan["side"] not in ("buy", "sell")
            or not all(math.isfinite(p) and p > 0 for p in (entry, stop, target))
            or not (stop < entry < target if buy else target < entry < stop)
            or abs(target - entry) + 1e-9 < abs(entry - stop) * min_rr):
        raise ValueError("Tick-aligned target below minimum reward/risk")
    plan.update(stop_loss_price=stop, take_profit_price=target, stop_loss=stop, take_profit=target,
                planned_rr_ratio=round(abs(target - entry) / abs(entry - stop), 4))


def fresh_quote(client, symbol, *, execution):
    # The ticker supplies the mark, never the executable bid/ask on India demo.
    split = client.india_demo_with_live_data is True and symbol in ("BTCUSD", "ETHUSD")
    if split and not execution:
        book = venue_depth(client, symbol, execution=False)
        spread = (book["ask"]-book["bid"])*100/book["bid"]
        if spread > get_asset_config(symbol)["max_spread_pct"]:
            raise ValueError("Wide production spread")
        return dict(bid_price=book["bid"], ask_price=book["ask"], spread_pct=spread,
                    data_timestamp=book["asof"]/1e6, obi_ratio=book["obi_ratio"])
    response = client.get_ticker(symbol, use_execution_venue=execution)
    tick = response.get("result") if response and response.get("success") else None
    if split and isinstance(tick, dict):
        book = venue_depth(client, symbol, execution=True)
        tick = dict(tick, quotes={"best_bid":book["bid"], "best_ask":book["ask"]})
    now = time.time()
    quote = normalize_quote(tick, now) if isinstance(tick, dict) else None
    if (not quote or now - quote["data_timestamp"] > system_config.data_freshness_max_seconds
            or quote["spread_pct"] > get_asset_config(symbol)["max_spread_pct"]
            or (client.india_demo_with_live_data is True and not tick.get("timestamp"))):
        venue = "execution" if execution else "market"
        raise ValueError(f"Missing, stale, crossed or wide {venue} quote")
    return quote


def check_market_signal(client, symbol, side, signal):
    """The original signal must still be valid, including after confirmation."""
    if client.india_demo_with_live_data is not True:
        raise ValueError("Demo execution venue changed")
    quote = fresh_quote(client, symbol, execution=False)
    price = quote["ask_price" if side == "buy" else "bid_price"]
    original = float(signal["entry_price"])
    stop, target = float(signal["stop_loss_price"]), float(signal["take_profit_price"])
    if (abs(price - original) * 100 > original * system_config.max_price_drift_pct
            or not (stop < price < target if side == "buy" else target < price < stop)):
        raise ValueError("Live signal has moved outside its price limits")
    return price, quote


def demo_quote(client, symbol, side, signal):
    live_price, live_quote = check_market_signal(client, symbol, side, signal)
    quote = fresh_quote(client, symbol, execution=True)
    price = quote["ask_price" if side == "buy" else "bid_price"]
    if "obi_ratio" in live_quote:
        if time.time() - live_quote["data_timestamp"] >= 10:
            raise ValueError("Production book expired during execution checks")
        quote["live_obi"] = live_quote["obi_ratio"]
    # Reject a grossly dislocated demo book even when both quotes are fresh.
    if abs(price - live_price) > live_price * 0.05:
        raise ValueError("Testnet and live prices differ by more than 5%")
    return quote


def demo_execution_plan(client, candidate, min_rr):
    """Map percentage distances once, before sizing and human approval."""
    if client.india_demo_with_live_data is not True or candidate.get("market_signal"):
        raise ValueError("Invalid demo conversion")
    symbol, side = candidate["symbol"], candidate["side"]
    signal = {k: candidate[k] for k in ("entry_price", "stop_loss_price", "take_profit_price",
                                        "planned_rr_ratio")}
    quote = demo_quote(client, symbol, side, signal)
    entry = quote["ask_price" if side == "buy" else "bid_price"]
    product = client.get_product_info(symbol)
    if (not product or product.get("symbol") != client.resolve_symbol(symbol)
            or not product.get("tick_size") or product.get("taker_commission_rate") is None):
        raise ValueError("Missing testnet contract details")
    scale = entry / float(signal["entry_price"])
    plan = dict(candidate, market_signal=signal, entry_price=entry, spread_pct=quote["spread_pct"],
                stop_loss_price=float(signal["stop_loss_price"]) * scale,
                take_profit_price=float(signal["take_profit_price"]) * scale,
                atr_14=float(candidate.get("atr_14") or 0) * scale)
    if "live_obi" in quote:
        flow = dict(candidate.get("order_flow_profile") or {})
        flow["order_book_imbalance"] = {"obi_ratio": quote["live_obi"]}
        plan["order_flow_profile"] = flow
    align_bracket(plan, product, min_rr)
    costs = execution_costs(symbol, quote["spread_pct"], product)
    plan["risk_cost_rate"] = costs.risk_rate(entry, plan["stop_loss_price"])
    return plan
