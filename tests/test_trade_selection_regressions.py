"""Offline checks for the selection, confirmation and settlement boundaries."""
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pytest

from multiagent_team.data_validator import MarketDataValidator, normalize_quote
from multiagent_team.regime_analyst import RegimeAnalystAgent
from multiagent_team.news_sentiment_agent import NewsSentimentAgent
from multiagent_team.orchestrator import MultiAgentTradingOrchestrator
from multiagent_team.strategy_agent import StrategyAgent
from multiagent_team.time_machine_agent import TimeMachineAgent
from scripts.audit_trade_selection import checks, candles
from src.config import system_config
from src.fill_reconciliation import reconcile_exit
from src.monitoring import SystemMonitor
from src.risk_manager import RiskManager, load_circuit_breaker_state
from src.technical_analysis import detect_fair_value_gaps
from src.trailing_stop_manager import TrailingStopManager


def test_offline_audit():
    assert [message for passed, message in checks() if not passed] == []


def test_scan_crosses_close_and_keeps_quotes_live():
    boundary = 1_800_000_000
    client = Mock()
    client.get_orderbook.return_value = {"success": False}

    def fetch(symbol, resolution, **kwargs):
        step = MarketDataValidator.RESOLUTION_SECONDS[resolution]
        end = boundary - boundary % step
        if symbol == "SOLUSD" and resolution == "15":
            end -= 3 * step
        return {"success": True, "result": candles(100, step, end - 99 * step)}

    client.get_candles.side_effect = fetch

    def ticker(symbol):
        clock.return_value = boundary + 10
        stamp = boundary + 9 if symbol == "BTCUSD" else boundary - 55
        return {"success": True, "result": dict(mark_price=100, bid=99.99, ask=100, timestamp=stamp)}

    client.get_ticker.side_effect = ticker
    with patch("time.time", return_value=boundary - 1) as clock:
        data = RegimeAnalystAgent(client).scan_universe(["BTCUSD", "ETHUSD", "SOLUSD"])["symbols_data"]
    assert set(data) == {"BTCUSD", "ETHUSD"}
    assert data["BTCUSD"]["signal_timestamp"] == data["ETHUSD"]["signal_timestamp"] == boundary - 900
    assert data["BTCUSD"]["quote_valid"]
    assert not data["ETHUSD"]["quote_valid"]
    assert data["ETHUSD"]["quote_issue"] == "stale_quote"


def test_unavailable_feed_is_distinct_from_no_setups(tmp_path):
    bot = Mock(symbols=["BTCUSD","ETHUSD"])
    bot.system_monitor = SystemMonitor(str(tmp_path / "metrics.json"))
    bot.emergency_controller.is_halted.return_value = (False, "")
    bot.portfolio_monitor.monitor_positions.return_value = {}
    bot.portfolio_monitor.cancel_stale_orders.return_value = []
    bot.client.get_positions.return_value = {"success": True, "result": []}
    bot.trailing_stop_manager.check_and_update_trailing_stops.return_value = []
    bot.news_sentiment.generate_sentiment_report.return_value = None
    bot.regime_analyst.scan_universe.return_value = {
        "symbols_data": {"ETHUSD": {"quote_valid": False, "quote_issue": "rate_limited"}}
    }
    result = MultiAgentTradingOrchestrator._run_cycle(bot, ["BTCUSD", "ETHUSD"])
    assert result["code"] == "DATA_UNAVAILABLE"
    report = bot.system_monitor.daily_report()
    assert report["rejections"] == {"DATA_UNAVAILABLE": 1, "QUOTE_VETO": 1}
    assert report["quote_issues"] == {"rate_limited": 1}
    bot.strategy_agent.find_best_candidates.assert_not_called()


@pytest.mark.parametrize("updates", [
    {"ask": None}, {"bid": 102}, {"timestamp": 900}, {"timestamp": 1020},
    {"bid": float("nan")}, {"mark_price": float("inf")},
])
def test_bad_quotes(updates):
    tick = dict(mark_price=100.5, bid=100, ask=101)
    assert normalize_quote({**tick, **updates}, 1000) is None


def test_gap_formation_requires_a_later_retest():
    h, l, c = [101, 101, 104, 105], [99, 99, 100, 103], [100, 100, 103, 104]
    gap = detect_fair_value_gaps(h, l, c)
    assert gap["bullish_fvgs"] and not gap["retest_active"]
    assert detect_fair_value_gaps(h + [105], l + [102], c + [104])["retest_active"]


def test_configured_floor_and_tick_alignment():
    with patch.object(system_config, "min_reward_to_risk", 2.2):
        assert StrategyAgent(adaptive_learner=Mock()).target_rr_ratio == 2.2
    orch = MultiAgentTradingOrchestrator.__new__(MultiAgentTradingOrchestrator)
    orch.client = Mock()
    orch.client.get_market_product_info.return_value = {"tick_size": "0.1"}
    orch.time_machine = Mock()
    orch.risk_manager = Mock(min_reward_to_risk=2.2)
    setup = dict(symbol="BTCUSD", side="sell", entry_price=100,
                 stop_loss_price=101.01, take_profit_price=97.79)
    orch._screen_history(setup, {}, {})
    assert setup["stop_loss_price"] == 101 and setup["take_profit_price"] == 97.7
    setup["take_profit_price"] = 98
    assert not orch._screen_history(setup, {}, {})["passed"]
    orch.time_machine.simulate_setup.assert_called_once()


def test_confirmation_requires_fresh_venue_positions_and_balance():
    orch = MultiAgentTradingOrchestrator.__new__(MultiAgentTradingOrchestrator)
    client = orch.client = Mock()
    orch.emergency_controller = Mock()
    orch.emergency_controller.is_halted.return_value = (False, "")
    orch.safety_controller = Mock()
    orch.safety_controller.validate_and_issue_token.return_value = {"passed": True}
    orch.risk_manager = Mock(min_reward_to_risk=2.2, max_risk_per_trade_pct=0.01)
    trade = dict(symbol="BTCUSD", side="buy", entry_price=100, stop_loss_price=99,
                 take_profit_price=102.2, estimated_liquidation_price=94, required_margin_usd=5,
                 contracts=1, contract_value=1, risk_budget=2)
    positions = []
    client.get_positions.return_value = {"success": True, "result": positions}
    balance = {"asset_symbol": "USD", "balance": 500, "available_balance": 250}
    client.get_wallet_balances.return_value = {"success": True, "result": [balance]}
    tick = {"mark_price": 100, "quotes": {"best_bid": 99.99, "best_ask": 100}}
    client.get_ticker.return_value = {"success": True, "result": tick}
    from tests.candle_fixtures import attach_trend
    attach_trend(orch, trade)
    trade["regular_trend_gate"] = True
    orch.regime_analyst.analyze_symbol.return_value.update(
        directional_bias="BULLISH", macro_15m={"macd": {"bias": "BULLISH"}})
    assert orch._fresh_safety(trade)["passed"]
    client.get_ticker.assert_called_with("BTCUSD", use_execution_venue=True)
    positions.append({"size": 1, "product_symbol": "ETHUSD"})
    assert not orch._fresh_safety(trade, approved=True)["passed"]
    positions.clear()
    balance["available_balance"] = 0
    assert not orch._fresh_safety(trade, approved=True)["passed"]
    balance["available_balance"] = 250
    tick["quotes"]["best_bid"] = 98
    assert not orch._fresh_safety(trade, approved=True)["passed"]
    tick["quotes"]["best_bid"] = 99.99
    assert orch._fresh_safety(trade, approved=True)["passed"]
    client.get_positions.return_value = {"success": False}
    assert not orch._fresh_safety(trade, approved=True)["passed"]
    assert orch.safety_controller.validate_and_issue_token.call_count == 2


def test_chunk_coverage_and_cache_expiry():
    client = Mock()
    def fetch(symbol, resolution, from_time, to_time):
        assert (to_time - from_time) // 900 < 2000
        return {"success": True, "result": candles((to_time - from_time + 1) // 900, start=from_time)}
    client.get_candles.side_effect = fetch
    agent = TimeMachineAgent(client)
    now = 1700006400
    with patch("time.time", return_value=now):
        a = agent._fetch_chunked_candles("BTCUSD", "15", 21)
        assert len(a["t"]) == 21 * 96 and a["t"][-1] == now - 900
        assert agent._fetch_chunked_candles("BTCUSD", "15", 21) == a
        assert client.get_candles.call_count == 2
    with patch("time.time", return_value=now + 900):
        assert agent._fetch_chunked_candles("BTCUSD", "15", 21)["t"][-1] == now


def test_settlement_requires_complete_fills_and_funding(tmp_path):
    client = Mock()
    client.get_positions.return_value = {"success": True, "result": []}
    client.get_funding_cost.return_value = None
    ledger = []
    client.get_fills.return_value = {"success": True, "result": ledger}
    state_file = str(tmp_path / "trail.json")
    risk, learner = Mock(), Mock()
    manager = TrailingStopManager(client, Mock(), state_file, risk, learner)
    manager.register_initial_trade("BTCUSD", "buy", 100, 98, 105, 3, trade_id="T1",
                                   entry_order_id=7, tp_order_id=8, dollar_risk_usd=6,
                                   trade_context=dict(contract_value=1, pattern_key="pattern_A"))
    def fill(fid, order, side, price, size):
        return dict(id=fid, order_id=order, product_symbol="BTCUSD", created_at=1700000000+fid,
                    side=side, price=price, size=size, commission="0.1")
    ledger.extend([fill(1, 5, "sell", 200, 3), fill(2, 7, "buy", 101, 3), fill(3, 8, "sell", 104, 1)])
    manager.check_and_update_trailing_stops()
    assert manager.state["BTCUSD"]["pending_exit"]
    risk.record_trade_outcome.assert_not_called()
    ledger.append(fill(4, 8, "sell", 107, 2))
    ledger.reverse()
    assert reconcile_exit(client, "BTCUSD", manager.state["BTCUSD"]) is None
    client.get_funding_cost.return_value = 0.2
    with patch("src.journal.record_trade_exit") as journal, patch("src.journal.get_performance_summary", return_value={}):
        manager.check_and_update_trailing_stops()
        manager.check_and_update_trailing_stops()
        assert journal.call_args.kwargs["exit_price"] == 106
        assert journal.call_count == 1
    risk.record_trade_outcome.assert_called_once_with(14.5, trade_id="T1")
    spec = learner.reflect_and_learn.call_args.kwargs["trade_spec"]
    assert spec["pattern_key"] == "pattern_A" and spec["gross_pnl"] == 15
    assert not manager.state


def test_loss_cooldown_survives_duplicate_and_restart(tmp_path):
    with patch("src.risk_manager.CIRCUIT_BREAKER_STATE_FILE", str(tmp_path / "risk.json")):
        risk = RiskManager(max_consecutive_losses=2, cooldown_seconds=60)
        risk.record_trade_outcome(-1, trade_id="one")
        risk.record_trade_outcome(-1, trade_id="one")
        assert load_circuit_breaker_state()["consecutive_losses"] == 1
        risk.record_trade_outcome(-1, trade_id="two")
        assert RiskManager().check_circuit_breaker(1000)["decision"] == "COOLDOWN"


def test_daily_counts_survive_restart(tmp_path):
    path = str(tmp_path / "metrics.json")
    monitor = SystemMonitor(path)
    monitor.record_trade_rejection("QUOTE_VETO", "BTCUSD", "missing bid", quote_issue="invalid_price_or_timestamp")
    monitor.finish_cycle({"code": "NO_SETUPS_FOUND"})
    monitor.finish_cycle(None)
    report = SystemMonitor(path).daily_report()
    assert report["completed"] == report["errors"] == 1
    assert report["by_symbol"]["BTCUSD"]["QUOTE_VETO"] == 1
    assert report["quote_issues"] == {"invalid_price_or_timestamp": 1}
    assert report["results"]["NO_SETUPS_FOUND"] == 1


def test_rate_limit_is_per_source():
    agent = NewsSentimentAgent.__new__(NewsSentimentAgent)
    agent.timeout, agent._feed_retry_at = 1, {}
    url = "https://example.invalid/a"
    with patch("urllib.request.urlopen", side_effect=HTTPError(url, 429, "", {"Retry-After": "600"}, None)) as fetch:
        agent.fetch_rss_feed("source", url)
        agent.fetch_rss_feed("source", url)
        agent.fetch_rss_feed("other", url + "b")
        assert fetch.call_count == 2

def test_news_does_not_find_ppi_inside_tapping():
    agent = NewsSentimentAgent.__new__(NewsSentimentAgent)
    article = agent.analyze_headline({"title": "Mesh expands into Brazil with acquisition, tapping Pix payments"})
    assert article.catalyst_category != "MACRO_FED"
    assert not article.is_critical_market_mover
    assert agent.analyze_headline({"title": "PPI report due tomorrow"}).catalyst_category == "MACRO_FED"

def test_profitable_control_reaches_risk_gate_with_22_floor():
    from multiagent_team.risk_gatekeeper import RiskGatekeeperAgent

    bars = candles(900)
    for i in range(30, 875, 5):
        bars["h"][i + 1] = 101.5
    candidate = dict(symbol="BTCUSD", side="buy", entry_price=100.0, stop_loss_price=99.6,
                     take_profit_price=100.88, spread_pct=0.01, planned_rr_ratio=2.2)
    machine = TimeMachineAgent()
    with patch.object(machine, "_matches_historical_strategy", side_effect=lambda **kw: kw["i"] % 5 == 0):
        # The final timeout crosses one settlement. Supply a known rate for the control.
        rates = {ts: 0.01 for ts in bars["t"] if ts % 28800 == 0}
        history = machine.simulate_setup(candidate, candles_15m=bars, funding_rates=rates)
        assert history["funding_events"] == 1 and history["missing_funding"] == 0
    assert history["passed"] and history["oos_valid"] and history["oos_expected_value_r"] > 0
    candidate["time_machine"] = history
    candidate["exposure_posture"] = {"risk_multiplier": 0.5, "exposure_ceiling_pct": 25,
                                      "max_allowed_positions": 1}
    client = Mock()
    client.get_product_info.return_value = dict(contract_value=0.1, lot_size=1, maintenance_margin_rate=0.01)
    client.get_positions.return_value = dict(success=True, result=[])
    client.get_wallet_balances.return_value = dict(success=True, result=[
        dict(asset_symbol="USD", balance=1000, available_balance=1000)])
    manager = RiskManager(min_reward_to_risk=2.2, max_risk_per_trade_pct=0.01)
    manager.check_circuit_breaker = Mock(return_value={"can_trade": True})
    gate = RiskGatekeeperAgent(client, manager)
    with patch.object(gate, "_calculate_past_success_boost", return_value=(1.5, "fixture")):
        approval = gate.evaluate_candidate(candidate)
    assert approval["gate_decision"] == "APPROVED"
    assert 0 < approval["dollar_risk_usd"] <= 5
    assert approval["risk_cost_rate"] == history["risk_cost_rate"]
    assert approval["initial_risk_usd"] == pytest.approx(
        approval["contracts"] * 0.1 * (0.4 + 100 * history["risk_cost_rate"]))
    history["paper_only"] = True
    assert gate.evaluate_candidate(candidate)["gate_decision"] == "REJECTED"
    history.pop("paper_only")
    candidate["exposure_posture"]["max_allowed_positions"] = 0
    assert gate.evaluate_candidate(candidate)["gate_decision"] == "REJECTED"
