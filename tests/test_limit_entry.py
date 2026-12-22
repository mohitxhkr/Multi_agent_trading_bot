"""No exchange traffic. Exercise approval, retry and IOC fill handling."""
from unittest.mock import Mock

import pytest

from multiagent_team.execution_agent import ExecutionAgent
from multiagent_team.orchestrator import MultiAgentTradingOrchestrator
from tests.candle_fixtures import attach_trend


@pytest.fixture(params=[("BTCUSD","buy"),("ETHUSD","sell"),("BTCUSD","sell"),("ETHUSD","buy")])
def setup(request, monkeypatch):
    symbol, side = request.param
    sign = 1 if side=="buy" else -1
    trade = dict(symbol=symbol, side=side, entry_price=100, stop_loss_price=100-sign,
                 take_profit_price=100+2*sign, estimated_liquidation_price=100-6*sign,
                 required_margin_usd=5, contracts=3, contract_value=1, risk_budget=5,
                 gate_decision="APPROVED", client_order_id="testcid", leverage=25)
    bot = MultiAgentTradingOrchestrator.__new__(MultiAgentTradingOrchestrator)
    attach_trend(bot, trade)
    bot._is_counter_trend_direction = Mock(return_value=False)
    bot.emergency_controller = Mock()
    bot.emergency_controller.is_halted.return_value = (False,"")
    bot.safety_controller = Mock()
    bot.safety_controller.validate_and_issue_token.return_value = dict(passed=True)
    bot.risk_manager = Mock(min_reward_to_risk=2, max_risk_per_trade_pct=.01)
    client = bot.client = Mock(india_demo_with_live_data=False,environment="mock")
    client.get_positions.return_value = dict(success=True,result=[])
    client.get_wallet_balances.return_value = dict(success=True,result=[
        dict(asset_symbol="USD",balance=2000,available_balance=2000)])
    client.set_leverage.return_value = dict(success=True,result=dict(leverage=25))
    client.round_to_tick.side_effect = lambda s,p:p
    bot.execution_agent = ExecutionAgent(client,Mock(),Mock())
    bot.execution_agent.state_manager.is_client_order_id_used.return_value = False
    monkeypatch.setattr("time.sleep",lambda seconds:None)
    tick = dict(mark_price=100, bid=100, ask=100)
    client.get_ticker.return_value = dict(success=True,result=tick)
    assert bot._fresh_safety(trade)["passed"]
    tick["ask" if sign==1 else "bid"] += sign*.01
    row = dict(id=123,state="cancelled",client_order_id="testcid",side=side,size=3,
               unfilled_size=1,average_fill_price=100,stop_loss_order_id=45,take_profit_order_id=46)
    client.place_bracket_order.return_value = dict(success=True,result=row)
    return bot,trade,tick,row


def test_quote_returns_and_partial_fill(setup):
    bot,trade,tick,row = setup
    c = bot.client
    c.get_ticker.side_effect = [dict(success=True,result=tick),dict(success=True,result=dict(tick,bid=100,ask=100))]
    gate, result = bot._submit_confirmed(trade)
    assert gate["passed"] and result["success"] and result["contracts"]==trade["contracts"]==2
    c.place_bracket_order.assert_called_once_with(
        symbol=trade["symbol"],size=3,side=trade["side"],order_type="limit_order",limit_price=100,
        ioc=True,stop_loss_price=trade["stop_loss_price"],take_profit_price=trade["take_profit_price"],
        client_order_id="testcid")
    assert bot.execution_agent.state_manager.save_position.call_args.kwargs["contracts"]==2
    c.place_order.assert_not_called()


def test_never_chase_or_resubmit(setup):
    bot,trade,tick,row = setup
    gate,result = bot._submit_confirmed(trade)
    assert gate["failure_code"]=="LIMIT_NOT_REACHED" and result is None
    bot.client.place_bracket_order.assert_not_called()
    tick.update(ask=100,bid=100)
    row.update(unfilled_size=3,average_fill_price=None)
    # Verified zero fill allows 1 bounded retry at the exact same approved price with a fresh client_order_id.
    bot.client.place_bracket_order.side_effect = [
        dict(success=True, result=dict(row, client_order_id="testcid")),
        dict(success=True, result=dict(row, client_order_id="testcid_r1")),
    ]
    gate,result = bot._submit_confirmed(trade)
    assert result["status"]=="UNFILLED" and not result["success"]
    assert bot.client.place_bracket_order.call_count == 2
    first_call, second_call = bot.client.place_bracket_order.call_args_list
    assert first_call.kwargs["limit_price"] == second_call.kwargs["limit_price"] == 100
    assert first_call.kwargs["client_order_id"] == "testcid"
    assert second_call.kwargs["client_order_id"] == "testcid_r1"
    bot.client.place_order.assert_not_called()
    bot.client.place_protective_stop.assert_not_called()
    bot.execution_agent.state_manager.save_position.assert_not_called()


def test_verified_zero_fill_succeeds_on_bounded_retry(setup):
    bot,trade,tick,row = setup
    tick.update(ask=100,bid=100)
    unfilled = dict(row, client_order_id="testcid", unfilled_size=3, average_fill_price=None)
    filled = dict(row, client_order_id="testcid_r1", unfilled_size=0, average_fill_price=100)
    bot.client.place_bracket_order.side_effect = [
        dict(success=True, result=unfilled),
        dict(success=True, result=filled),
    ]
    gate,result = bot._submit_confirmed(trade)
    assert gate["passed"] and result["success"] and result["contracts"] == 3
    assert bot.client.place_bracket_order.call_count == 2
    assert bot.client.place_bracket_order.call_args_list[1].kwargs["limit_price"] == 100


def test_timeout_unknown_fill_no_market_fallback(setup):
    bot,trade,tick,row = setup
    tick.update(ask=100,bid=100)
    bot.client.place_bracket_order.side_effect = TimeoutError
    bot.client.get_order_by_client_id.return_value = dict(success=False)
    _,result = bot._submit_confirmed(trade)
    assert result["status"]=="UNKNOWN"
    bot.client.place_bracket_order.assert_called_once()
    bot.client.place_order.assert_not_called()
    bot.client.close_position.assert_not_called()


def test_stop_crossing_still_blocks(setup):
    bot,trade,tick,row = setup
    tick["mark_price"] = trade["stop_loss_price"]
    gate,result = bot._submit_confirmed(trade)
    assert not gate["passed"] and result is None
    bot.client.place_bracket_order.assert_not_called()
