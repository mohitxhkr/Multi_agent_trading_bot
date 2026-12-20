"""Require the regular agents to corroborate each SC29 entry and add."""
import logging
import math
import time

from .demo import Blocked, demo, require
from src.trade_policy import trend_warning

LOG = logging.getLogger("demo-workflow")


def qualify(o, trade):
    """Validate before the card and again before any exchange mutation."""
    symbol = trade["symbol"]
    demo(o.client)
    require(not o.emergency_controller.is_halted()[0], "paused")
    portfolio = o.portfolio_monitor.monitor_positions()
    require(portfolio.get("overall_status") in ("HEALTHY","WARNING")
            and portfolio.get("exchange_sync_status")=="SYNCHRONIZED"
            and portfolio.get("stale_data_status",{}).get("is_stale") is False
            and portfolio.get("protective_order_status",{}).get("all_protected") is True,
            "PORTFOLIO_VETO")
    scan = o.regime_analyst.scan_universe(["BTCUSD","ETHUSD"],resolution="15")
    assets = scan.get("symbols_data",{})
    require(all(assets.get(s,{}).get("status") in ("CONFIRMED","PROVISIONAL")
                and not assets[s].get("error") for s in ("BTCUSD","ETHUSD")), "REGIME_VETO")
    raw = assets[symbol]
    from src.entry_quality import price_action
    issue = price_action(raw.get("_raw_candles_5m"), trade["side"], trade["strategy_name"], symbol,
                         scalp=True, sideways=trade["sideways"])
    if issue:
        raise Blocked(issue)
    snapshot = raw.get("trend_snapshot")
    warning = trend_warning(snapshot, trade["side"], time.time(), scalp=True,
                            sideways=trade.get("sideways") is True, adding=bool(trade.get("parent")))
    if warning:
        raise Blocked(warning)
    trade["trend_snapshot"] = snapshot
    for key,profile in (("order_blocks","order_block_profile"),("area_of_interest","area_of_interest_profile")):
        intraday = (raw.get("macro_15m") or {}).get(key)
        if intraday or raw.get(key):
            trade[profile] = dict(intraday or raw[key],timeframe="15m" if intraday else "1h")
    require(not raw.get("news_blocked"), "NEWS_VETO")
    news = o._collect_news_sentiment_safe()
    if news is None:
        LOG.warning("SC29 sentiment unavailable. Retaining market and event vetoes.")
    posture = o.exposure_coach.evaluate_market_posture(
        scan_results=scan, active_positions_count=portfolio["active_count"], sentiment_report=news)
    require(posture and posture.get("cash_priority") is False, "CASH_PRIORITY")
    veto = o._check_exposure_posture_gate(posture,symbol=symbol,side=trade["side"])
    if veto:
        raise Blocked(veto[0])
    require(posture.get("direction_bias") in ("BOTH","LONGS_ONLY" if trade["side"]=="buy" else "SHORTS_ONLY"), "DIRECTION_BIAS_VETO")
    if trade.get("parent"):
        require(not o._is_counter_trend_direction(trade["side"],raw), "COUNTER_TREND_VETO")
    strategy_veto = o.strategy_agent.evaluate_demo_scalp(raw,trade)
    if strategy_veto:
        raise Blocked(strategy_veto)
    # Minimum movement must cover estimated round-trip taker fees and slippage.
    from .worker import TAKER, PROFILES
    costs = 2*(TAKER+PROFILES[symbol][3])
    entry = trade["entry_price"]
    require(abs(entry-trade["take_profit_price"])/entry>costs, "COST_VETO")
    try:
        tm = o.time_machine.simulate_demo_scalp(symbol,trade["signal_end"],trade["sideways"],trade["side"])
    except Exception as exc:
        raise Blocked("TIME_MACHINE_ERROR") from exc
    if not isinstance(tm,dict) or tm.get("passed") is not True:
        LOG.info("SC29 %s Time Machine veto: %s",symbol,tm)
        raise Blocked("TIME_MACHINE_VETO")
    require(tm.get("status") in ("INSUFFICIENT_DATA","CAUTION","POSITIVE_SAMPLE")
            and (tm["sample_size"]==0 and tm["status"]=="INSUFFICIENT_DATA"
                 or tm["sample_size"]>0 and all(math.isfinite(float(tm[k])) for k in
                                                ("win_rate_pct","expected_value_r"))),
            "TIME_MACHINE_INCOMPLETE")
    trade.update(scalp_history=tm,posture=posture["posture"],risk_multiplier=float(posture["risk_multiplier"]),
                 allowed_positions=int(posture["max_allowed_positions"]),checked_at=time.time())
