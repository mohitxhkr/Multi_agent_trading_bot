from unittest.mock import Mock

import pytest

from multiagent_team.orchestrator import MultiAgentTradingOrchestrator


def make_bot(positions=(), bias="BOTH"):
    bot = MultiAgentTradingOrchestrator.__new__(MultiAgentTradingOrchestrator)
    bot.symbols = ["BTCUSD", "ETHUSD"]
    bot.emergency_controller = Mock()
    bot.emergency_controller.is_halted.return_value = (False, "")
    bot.client = Mock()
    bot.client.get_positions.return_value = {"success": True, "result": list(positions)}
    bot._collect_news_sentiment_safe = Mock(return_value=None)
    bot.regime_analyst = Mock()
    assets = {s: {"symbol": s, "regime": "TRENDING_UP", "directional_bias": "BULLISH",
                  "macro_4h": {"regime": "MACRO_BULLISH"}, "mark_price": 100,
                  "atr_14": 1, "quote_valid": True} for s in bot.symbols}
    bot.regime_analyst.scan_universe.return_value = {"symbols_data": assets}
    bot.exposure_coach = Mock()
    bot.exposure_coach.evaluate_market_posture.return_value = {
        "cash_priority": False, "direction_bias": bias, "posture": "MODERATE_SELECTIVE"}
    bot.strategy_agent = Mock()
    bot.strategy_agent.find_best_candidates.side_effect = lambda scan: [
        {"symbol": s, "side": "buy"} for s in scan["symbols_data"]]
    bot.strategy_agent.get_last_rejection.return_value = None
    def trend_gate(candidates, scan_results, **kwargs):
        bot._trend_orderflow_rejections = {}
        return candidates
    bot._apply_trend_orderflow_gate = trend_gate
    bot._get_proposal_cooldowns = Mock(return_value={})
    bot._review_scan = Mock(side_effect=lambda candidates, *args: candidates)
    bot.notify_telegram_rejection = Mock()
    return bot


@pytest.mark.parametrize("held,other", [("BTCUSD", "ETHUSD"), ("ETHUSD", "BTCUSD")])
def test_held_winner_does_not_hide_other_asset(held, other):
    bot = make_bot([{"product_symbol": held, "size": 1, "unrealized_pnl": 2, "entry_price": 95}])
    candidates = bot.propose_on_demand_trade()
    assert {c["symbol"] for c in candidates} == {held, other}
    assert next(c for c in candidates if c["symbol"] == held)["is_scale_in"]
    assert not next(c for c in candidates if c["symbol"] == other).get("is_scale_in")
    assert set(bot.regime_analyst.scan_universe.call_args.args[0]) == {"BTCUSD", "ETHUSD"}


def test_losing_position_does_not_create_add_or_hide_other_asset():
    bot = make_bot([{"product_symbol": "ETHUSD", "size": 1, "unrealized_pnl": -2}])
    candidates = bot.propose_on_demand_trade()
    assert [c["symbol"] for c in candidates] == ["BTCUSD"]


def test_requested_side_and_posture_apply_to_all_candidates():
    bot = make_bot([{"product_symbol": "ETHUSD", "size": 1, "unrealized_pnl": 2}], bias="SHORTS_ONLY")
    result = bot.propose_on_demand_trade(side="buy")
    assert result["code"] == "NO_SETUPS_FOUND"
    assert "DIRECTION_BIAS_VETO" in result["reason"]
    bot._review_scan.assert_not_called()


def test_missing_exposure_assessment_stops_portfolio_scan():
    bot = make_bot()
    bot.exposure_coach.evaluate_market_posture.side_effect = ValueError("unavailable")
    assert bot.propose_on_demand_trade()["code"] == "EXPOSURE_UNAVAILABLE"
    bot._review_scan.assert_not_called()


def test_requested_add_cannot_reverse_existing_position():
    bot = make_bot([{"product_symbol": "ETHUSD", "size": 1, "unrealized_pnl": 2}])
    bot.regime_analyst.analyze_symbol.return_value = {
        "symbol": "ETHUSD", "mark_price": 100, "current_price": 100, "regime": "TRENDING_UP"}
    bot.client.get_ticker.return_value = {"success": True, "result": {"mark_price": 100}}
    result = bot.propose_on_demand_trade(symbol="ETHUSD", side="sell")
    assert result["code"] == "POSITION_DIRECTION_MISMATCH"
    bot._review_scan.assert_not_called()


@pytest.mark.parametrize("bias,allowed,blocked", [
    ("SHORTS_ONLY", "sell", "buy"), ("LONGS_ONLY", "buy", "sell")])
def test_posture_filter_uses_direction_for_every_regular_strategy(bias, allowed, blocked):
    bot = make_bot(bias=bias)
    candidates = [{"symbol": "BTCUSD", "side": allowed, "strategy_name": "Pullback"},
                  {"symbol": "ETHUSD", "side": blocked, "strategy_name": "Sweep Reversal"}]
    selected, rejected = bot._filter_posture_candidates(candidates, {
        "cash_priority": False, "direction_bias": bias}, {"symbols_data": {}})
    assert selected == candidates[:1]
    assert rejected["ETHUSD"][0] == "DIRECTION_BIAS_VETO"


def test_cash_priority_blocks_all_regular_candidates():
    bot = make_bot()
    selected, rejected = bot._filter_posture_candidates(
        [{"symbol": "BTCUSD", "side": "buy"}, {"symbol": "ETHUSD", "side": "sell"}],
        {"cash_priority": True, "direction_bias": "BOTH"}, {"symbols_data": {}})
    assert not selected
    assert {v[0] for v in rejected.values()} == {"CASH_PRIORITY"}


@pytest.mark.parametrize("side,sweep,bias", [
    ("buy", "BULLISH_SSL_SWEEP", "SHORTS_ONLY"),
    ("sell", "BEARISH_BSL_SWEEP", "LONGS_ONLY")])
def test_confirmed_sweep_exception_requires_matching_evidence(side, sweep, bias):
    bot = make_bot()
    candidate = {"symbol": "BTCUSD", "side": side, "strategy_name": "Sweep Reversal"}
    posture = {"cash_priority": False, "direction_bias": bias}
    raw = {"macro_15m": {"liquidity": {"sweep_type": sweep, "mss_confirmed": True}}}
    scan = {"symbols_data": {"BTCUSD": raw}}
    assert bot._filter_posture_candidates([candidate], posture, scan) == ([candidate], {})
    raw["macro_15m"]["liquidity"]["mss_confirmed"] = False
    assert not bot._filter_posture_candidates([candidate], posture, scan)[0]
    raw["macro_15m"]["liquidity"].update(mss_confirmed=True)
    assert not bot._filter_posture_candidates([dict(candidate, is_scale_in=True)], posture, scan)[0]
    assert not bot._filter_posture_candidates([candidate], dict(posture, cash_priority=True), scan)[0]


def test_review_continues_after_one_asset_is_rejected():
    bot = make_bot()
    del bot._review_scan
    bot._attach_zones = Mock()
    bot._screen_history = Mock(return_value={"passed": True})
    bot._review_candidate = Mock(side_effect=[
        {"status": "REJECTED", "code": "RISK_GATEKEEPER_VETO"},
        {"status": "SUCCESS", "symbol": "ETHUSD"}])
    candidates = [{"symbol": s, "side": "buy"} for s in ("BTCUSD", "ETHUSD")]
    result = bot._review_scan(candidates, {"symbols_data": {"BTCUSD": {}, "ETHUSD": {}}},
                              {}, None, None)
    assert result["symbol"] == "ETHUSD"
    assert bot._review_candidate.call_count == 2


def test_history_failure_on_one_asset_does_not_hide_other_asset():
    bot = make_bot()
    del bot._review_scan
    bot._attach_zones = Mock()
    bot._screen_history = Mock(side_effect=[{"passed": False, "reason": "missing"},
                                          {"passed": True}])
    bot._review_candidate = Mock(return_value={"status": "SUCCESS", "symbol": "ETHUSD"})
    candidates = [{"symbol": s, "side": "buy"} for s in ("BTCUSD", "ETHUSD")]
    result = bot._review_scan(candidates, {"symbols_data": {"BTCUSD": {}, "ETHUSD": {}}},
                              {}, None, None)
    assert result["symbol"] == "ETHUSD"
    assert bot._review_candidate.call_count == 1
