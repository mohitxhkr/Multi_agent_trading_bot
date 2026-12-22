from unittest.mock import MagicMock, patch

import pytest
import requests

import server
from multiagent_team.orchestrator import MultiAgentTradingOrchestrator
from src.delta_client import DeltaExchangeClient, verified_positions
from src.monitoring import SystemMonitor
from src.telegram_bot import TelegramConfirmationBot


OUTAGE = {"success": False, "status_code": 503, "error": {"message": "<html>private</html>"}}


def test_signed_read_retries_with_fresh_timestamp_and_recovers():
    client = DeltaExchangeClient("test", "secret")
    first = MagicMock(status_code=503)
    second = MagicMock(status_code=200)
    second.json.return_value = {"success": True, "result": []}
    client.session.request = MagicMock(side_effect=[first, second])
    with patch("src.delta_client.time.sleep"), patch("src.delta_client.time.time", side_effect=[100, 107]):
        assert verified_positions(client.get_positions()) == []
    a, b = [c.kwargs["headers"] for c in client.session.request.call_args_list]
    assert (a["timestamp"], b["timestamp"]) == ("100", "107")
    assert a["signature"] != b["signature"]


@pytest.mark.parametrize("method, attempts", [("GET", 3), ("POST", 1)])
def test_gateway_html_is_discarded_and_post_is_not_replayed(method, attempts):
    client = DeltaExchangeClient("test", "secret")
    response = MagicMock(status_code=503, text="<html>private</html>")
    response.json.side_effect = ValueError
    client.session.request = MagicMock(return_value=response)
    with patch("src.delta_client.time.sleep"):
        result = client._request(method, "/v2/orders")
    assert result["status_code"] == 503 and "private" not in str(result)
    assert client.session.request.call_count == attempts


def test_order_timeout_is_not_replayed_with_new_signature():
    client = DeltaExchangeClient("test", "secret")
    client.session.request = MagicMock(side_effect=requests.ReadTimeout())
    result = client._request("POST", "/v2/orders")
    assert result["error"]["code"] == "NETWORK_ERROR"
    client.session.request.assert_called_once()


@pytest.mark.parametrize("rows", [None, {}, [None], [{}], [{"size": "nan"}], [{"size": 1}]])
def test_invalid_positions_never_indicate_flat(rows):
    assert verified_positions({"success": True, "result": rows}) is None


def test_health_and_telegram_never_report_zero_during_outage(tmp_path):
    orch = MagicMock()
    orch.system_monitor = SystemMonitor(str(tmp_path / "metrics.json"))
    orch.system_monitor.record_history_screen({"passed": False, "expected_value_r": -0.25})
    orch.system_monitor.finish_cycle({"code": "TIME_MACHINE_VETO"})
    orch.client.test_connection.return_value = {"authenticated": False}
    orch.client.get_wallet_balances.return_value = OUTAGE
    orch.client.get_positions.return_value = OUTAGE
    orch.client.get_open_orders.return_value = OUTAGE
    health = server._fetch_exchange_diagnostics(orch.client)
    assert health["active_positions_count"] is None and not health["positions_success"]
    assert "503" in health["positions_error"] and "private" not in str(health)
    bot = TelegramConfirmationBot("test", "123")
    bot.send_message = MagicMock()
    for cmd in ("/positions", "/status"):
        bot._handle_command(cmd, orch, full_text=cmd)
        message = bot.send_message.call_args.args[0]
        assert "503" in message and "private" not in message
        assert "unknown" in message.lower() and "$0.00" not in message
    assert "0/1" in message
    orch.emergency_controller.is_halted.return_value = (False, "")
    result = MultiAgentTradingOrchestrator.propose_on_demand_trade(orch)
    assert result["code"] == "POSITIONS_UNAVAILABLE"
    assert "503" in result["reason"] and "negative net expectancy" in result["reason"]
    orch._evaluate_risk.assert_not_called()
    orch._execute_proposal_flow.assert_not_called()
    orch.client.get_positions.return_value = {"success": True, "result": []}
    bot._handle_command("/positions", orch)
    assert "No open positions" in bot.send_message.call_args.args[0]


def test_market_scans_continue_but_approval_cannot_cross_missing_account(tmp_path):
    orch = MagicMock()
    orch.system_monitor = SystemMonitor(str(tmp_path / "metrics.json"))
    orch.emergency_controller.is_halted.return_value = (False, "")
    orch.symbols = ["BTCUSD"]
    orch.client.get_positions.return_value = OUTAGE
    orch.client.get_wallet_balances.return_value = {"success": True, "result": [{"asset_symbol": "USDT", "balance": 1000.0, "available_balance": 1000.0}]}
    orch.client.get_open_orders.return_value = {"success": True, "result": []}
    orch.client.get_ticker.return_value = {"success": True, "result": {"mark_price": 70000.0, "bid": 69999.0, "ask": 70001.0}}
    orch.portfolio_monitor.monitor_positions.return_value = {"exchange_sync_status": "UNKNOWN", "active_count": 0, "total_unrealized_pnl_usd": 0.0}
    orch.portfolio_monitor.cancel_stale_orders.return_value = []
    orch.portfolio_monitor.check_portfolio_health.return_value = {"status": "HEALTHY"}
    orch.trailing_stop_manager.check_and_update_trailing_stops.return_value = []
    orch.regime_analyst.scan_universe.return_value = {
        "symbols_data": {"BTCUSD": {"quote_valid": True, "mark_price": 70000.0}},
        "overall_market_regime": "STRONG_BULLISH",
        "btc_adx": 25.0,
        "btc_volatility_state": "NORMAL"
    }
    orch.news_sentiment.generate_sentiment_report.return_value = None
    orch.exposure_coach.evaluate_market_posture.return_value = {"posture": "MODERATE_SELECTIVE", "health_score": 65, "breadth_pct": 70.0, "cash_priority": False, "direction_bias": "LONGS_ONLY"}
    orch.strategy_agent.find_best_candidates.return_value = [
        dict(symbol="BTCUSD", side="buy", strategy_name="test", score=90, planned_rr_ratio=2.2)]
    orch._apply_trend_orderflow_gate = MagicMock(side_effect=lambda c, s, **kw: c)
    orch._screen_history.return_value = dict(passed=True, win_rate_pct=60, expected_value_r=0.3, profit_factor=2)
    orch._evaluate_risk = MagicMock()
    orch._execute_proposal_flow = MagicMock()
    orch.check_and_dispatch_level_breakout_alerts = MagicMock()
    orch._trend_orderflow_rejections = {}
    orch._filter_posture_candidates.side_effect = lambda candidates, *_: (candidates, {})
    orch.state_manager.save_market_posture = MagicMock()
    result = MultiAgentTradingOrchestrator._run_cycle(orch, ["BTCUSD"])
    assert result["code"] == "POSITIONS_UNAVAILABLE"
    orch._screen_history.assert_called_once()
    orch.state_manager.reconcile_positions_with_exchange.assert_not_called()
    orch.check_and_dispatch_level_breakout_alerts.assert_not_called()
    orch._evaluate_risk.assert_not_called()
    orch._execute_proposal_flow.assert_not_called()
