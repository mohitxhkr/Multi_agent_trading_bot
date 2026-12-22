import time
from unittest.mock import Mock

import pytest

from multiagent_team import proposal_history as history
from multiagent_team.execution_agent import ExecutionAgent
from multiagent_team.risk_gatekeeper import RiskGatekeeperAgent
from multiagent_team.strategy_agent import confluence_score
from multiagent_team.time_machine_agent import TimeMachineAgent
from src.risk_manager import RiskManager
from src.telegram_bot import TelegramConfirmationBot


def demo():
    client = Mock(environment="testnet_india",base_url="https://cdn-ind.testnet.deltaex.org")
    client.get_positions.return_value = dict(success=True,result=[])
    client.get_wallet_balances.return_value = dict(success=True,result=[
        dict(asset_symbol="USD",balance="200",available_balance="200")])
    client.get_product_info.return_value = dict(contract_value=".001",maintenance_margin_rate=".01")
    client.get_max_leverage.return_value = 50
    client.resolve_symbol.side_effect = lambda s:s
    return client


def proposal():
    return dict(symbol="ETHUSD",strategy_name="Momentum",side="buy",entry_price=100,
                stop_loss_price=99,take_profit_price=102,score=142,leverage=25)


def feed():
    end = int(time.time())//900*900
    return dict(t=list(range(end-400*900,end,900)),o=[100]*400,c=[100]*400,
                l=[98]*400,h=[103]*400,v=[100]*400)


@pytest.mark.parametrize("side",["buy","sell"])
def test_regular_entry_bar_and_streak(side):
    data = feed()
    trade = proposal()
    if side=="sell":
        trade.update(side=side,stop_loss_price=101,take_profit_price=98)
    agent = TimeMachineAgent(demo())
    agent._matches_historical_strategy = lambda **kw: kw["i"] in range(30,55,5)
    result = agent.simulate_setup(trade,data,data)
    assert result["policy"]=="REGULAR_DEMO" and not result["passed"]
    assert result["verdict"]=="RECENT_LOSS_STREAK"
    assert result["losses"]==result["ambiguous_cases"]==5
    # Both the outcome and initial risk include the same trading-cost reserve.
    assert result["expected_value_r"] == pytest.approx(-1,abs=.002)
    assert result["risk_cost_rate"] > 0


def test_no_matches_and_bad_feed_are_distinct():
    data = feed()
    agent = TimeMachineAgent(demo())
    agent._matches_historical_strategy = lambda **kw: False
    result = agent.simulate_setup(proposal(),data,data)
    assert result["passed"] and result["verdict"]=="INSUFFICIENT_DATA"
    assert result["win_rate_pct"] is result["expected_value_r"] is None
    data["t"][8] += 1
    assert not agent.simulate_setup(proposal(),data,data)["passed"]


def test_demo_gate_and_execution():
    client = demo()
    rm = RiskManager(min_reward_to_risk=2)
    rm.check_circuit_breaker = Mock(return_value={"can_trade":True})
    gate = RiskGatekeeperAgent(client,rm)
    trade = dict(proposal(),entry_price=3870,stop_loss_price=3850,take_profit_price=3910,
                 time_machine=dict(policy="REGULAR_DEMO",verdict="CAUTION",passed=True,
                                   win_rate_pct=40,expected_value_r=-.1))
    decision = gate.evaluate_candidate(trade)
    assert decision["gate_decision"]=="APPROVED", decision
    assert decision["leverage"]==25
    agent = ExecutionAgent(client,Mock(),Mock())
    assert not agent.execute_approved_trade(decision)["success"]
    from multiagent_team.deterministic_safety_controller import DeterministicSafetyController
    signer = DeterministicSafetyController(rm,Mock())
    agent.approval_controller = signer
    payload = dict(decision,owner_confirmed=True,expires_at=time.time()+60)
    token = dict(valid=True,expires_at=payload["expires_at"],payload=payload,
                 signature=signer._generate_token_signature(payload))
    agent.state_manager.is_client_order_id_used.return_value = False
    expired = dict(decision, approval_expiry=time.time()-1)
    denied = agent.execute_approved_trade(expired, execution_token=token)
    assert not denied["success"] and "expired" in denied["error"]
    client.set_leverage.assert_not_called()
    client.set_leverage.return_value = dict(success=True,result=dict(leverage=10))
    result = agent.execute_approved_trade(decision,execution_token=token)
    assert not result["success"] and "25x" in result["error"]
    client.set_leverage.assert_called_once_with("ETHUSD",25)
    client.set_leverage.reset_mock()
    client.get_max_leverage.return_value = 20
    assert gate.evaluate_candidate(trade)["gate_decision"]=="REJECTED"
    for symbol in ("SOLUSD","PAXGUSD"):
        assert gate.evaluate_candidate(dict(trade,symbol=symbol))["gate_decision"]=="REJECTED"
        assert not agent.execute_approved_trade(dict(decision,symbol=symbol))["success"]
    client.set_leverage.assert_not_called()


def test_card_and_advisory_isolation(monkeypatch):
    trade = proposal()
    assert confluence_score(142)==96.34
    bot = TelegramConfirmationBot()
    monkeypatch.setattr(history,"_snapshots",{})
    assert "unavailable" in bot.format_trade_proposal_card(trade)
    end = 200*history.DAY
    rows = [(end-i*history.DAY,-1) for i in range(100,0,-1)]
    stats = history.summarize(rows,end)
    assert stats==history.summarize(rows,end)
    assert stats[90]["trades"]==90 and stats[180]["trades"]==100
    assert stats[90]["mc"]["risk_of_ruin"]==1
    assert stats[90]["mc"]["max_drawdown"]["p50"]==pytest.approx(1-.99**90,abs=1e-6)
    assert history.summarize(rows[:2],end)[180]["mc"]["simulations"]==0
    monkeypatch.setitem(history._snapshots,("ETHUSD",False),(end,None))
    monkeypatch.setitem(history._snapshots,("ETHUSD",True),(end,None))
    monkeypatch.setattr(history,"report",lambda *args:stats)
    card = bot.format_trade_proposal_card(trade)
    assert "96.34/100" in card and "142/100" not in card and len(card)<4000
    for text in (card,history.section(trade,True)):
        assert "Wins <b>0</b>" in text and "Losses <b>90</b>" in text and "180" not in text
        assert "Monte Carlo" in text and "1,000 simulations" in text
    assert trade==proposal()


def test_new_card_keeps_live_zones_and_owner_privacy(monkeypatch):
    monkeypatch.setattr(history,"_snapshots",{})
    trade = dict(proposal(), trade_id="id-A",contracts=3,required_margin_usd=72,
                 dollar_risk_usd=4, strategy_name="Institutional_Test_142pts",
                 area_of_interest_profile={"timeframe":"15m","nearest_demand_aoi":{"low":97,"high":98}},
                 order_block_profile={"timeframe":"1h","retest_type":"BEARISH_OB_RETEST",
                                      "active_retest_ob":{"low":104,"high":106}},
                 time_machine=dict(candles=400,verdict="INSUFFICIENT_DATA",sample_size=0))
    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    owner = bot.format_trade_proposal_card(trade,90)
    public = bot.format_subscriber_trade_proposal_card(trade)
    for card in (owner,public):
        assert "━━" in card and "<u>" in card
        assert "<b>Risk to Reward Ratio:</b> <b>1 : 2.00</b>" in card
        assert "<code>$100.00</code>" in card and "<b>PROFILE:</b> Regular" in card
        assert card.index("📍 <b>Entry:") < card.index("🛑 <b>Stop Loss:") < card.index("🎯 <b>Take Profit:") < card.index("📊 <b>Backtest")
        assert "142pts" not in card and "96.34/100" in card
        assert "15m · nearest demand" in card and "$97.00 – $98.00" in card
        assert "1h · retest bearish" in card and "$104.00 – $106.00" in card
        assert "400 × 15m" not in card and "Backtest Result · 90 Days" in card
        assert "0.0% wins" not in card
    for private in ("id-A","$72.00","$4.00","25x","3 contracts","Tap below","90s"):
        assert private in owner and private not in public


def test_demo_minimum_and_account_cap(monkeypatch):
    from src.config import system_config
    from multiagent_team.orchestrator import MultiAgentTradingOrchestrator
    monkeypatch.setattr(system_config,"min_reward_to_risk",2.2)
    bot = MultiAgentTradingOrchestrator(client=demo(),interactive=False)
    assert bot.risk_manager.min_reward_to_risk == bot.strategy_agent.target_rr_ratio == 2
    assert bot.safety_controller.minimum_rr() == 2
    assert set(bot.symbols)=={"BTCUSD","ETHUSD"}
    bot.client.get_positions.return_value=dict(success=True,result=[
        dict(product_symbol="A",size=1),dict(product_symbol="B",size=1)])
    result = bot.risk_gatekeeper.evaluate_candidate(proposal())
    assert result["gate_decision"]=="REJECTED" and "concurrency" in result["reason"]


def test_read_only_scalp_and_regular_levels(monkeypatch):
    from types import SimpleNamespace
    from src.telegram_subscriber_manager import TelegramSubscriberManager
    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    bot.chat_id = "1"
    manager = TelegramSubscriberManager.__new__(TelegramSubscriberManager)
    manager.load_subscribers = lambda: {
        "1": dict(chat_id="1"), "2": dict(chat_id="2"),
        "3": dict(chat_id="3", active=False), "4": dict(chat_id="4", levels_enabled=False)}
    monkeypatch.setenv("TELEGRAM_SUBSCRIBER_CHAT_IDS","3,4")
    monkeypatch.delenv("TELEGRAM_CHANNEL_ID", raising=False)
    bot.subscriber_manager = manager
    monkeypatch.setattr("src.telegram_bot.threading.Thread", lambda target, daemon: SimpleNamespace(start=target))
    bot.send_message = Mock()
    trade = dict(proposal(), trade_id="secret-id", contracts=4, required_margin_usd=25)
    bot.broadcast_signal(trade,"1",time.time()+60)
    bot.send_message.assert_called_once()
    msg = bot.send_message.call_args.args[0]
    assert bot.send_message.call_args.kwargs == dict(chat_id="2", reply_markup=None)
    assert "Planned trailing" not in msg and "+1.2R" not in msg and "🛑 <b>Stop Loss:" in msg
    assert "secret-id" not in msg and "4 contracts" not in msg and "25x" not in msg
    trade.update(scalp_history=dict(status="CAUTION"),posture="TEST",approve_by="12:00 IST",side="sell",
                 stop_loss_price=101,take_profit_price=98)
    bot.broadcast_signal(trade,"1",time.time()+60)
    msg = bot.send_message.call_args.args[0]
    assert bot.send_message.call_count == 2 and "<b>PROFILE:</b> Regular" in msg and "29-minute scalp" not in msg and "secret-id" not in msg
    assert "Planned trailing" not in msg and bot.send_message.call_args.kwargs["reply_markup"] is None
    bot.broadcast_signal(trade,"1",time.time()-1)
    assert bot.send_message.call_count == 2


def test_strict_low_ev_returns_a_veto_without_exception():
    client = demo()
    client.environment = "production"
    trade = dict(proposal(), time_machine=dict(passed=True,win_rate_pct=70,expected_value_r=0.1))
    decision = RiskGatekeeperAgent(client, RiskManager()).evaluate_candidate(trade)
    assert decision["gate_decision"] == "REJECTED" and "Low Expectancy Veto" in decision["reason"]


def test_trail_reports_only_successful_edits_to_subscribers(tmp_path):
    from src.trailing_stop_manager import TrailingStopManager
    client, notifier = Mock(), Mock(chat_id="owner")
    notifier.subscriber_manager.get_active_subscribers.return_value = [
        dict(chat_id="owner"), dict(chat_id="guest")]
    manager = TrailingStopManager(client, notifier, str(tmp_path/"state.json"), Mock(), Mock())
    manager._is_market_highly_volatile = lambda state: False
    manager.register_initial_trade("BTCUSD","buy",100,99,103,1)
    manager.state["BTCUSD"]["fill_notified"] = True
    client.get_positions.return_value = dict(success=True, result=[
        dict(product_symbol="BTCUSD",product_id=1,size=1,entry_price=100,mark_price=102.8)])
    client.get_open_orders.return_value = dict(success=True, result=[
        dict(product_id=1,id=2,stop_order_type="stop_loss_order",stop_price=99,side="sell",size=1,reduce_only=True,state="pending",order_type="market_order",stop_trigger_method="mark_price"),
        dict(product_id=1,id=3,order_type="stop_market_order",stop_order_type="take_profit_order",stop_price=103,side="sell")])
    client.round_to_tick.side_effect = lambda symbol, price: price
    def edit(**kwargs):
        if client.edit_order.call_count != 2:
            return dict(success=False)
        client.get_open_orders.return_value["result"][0]["stop_price"] = kwargs["stop_price"]
        return dict(success=True)
    client.edit_order.side_effect = edit
    assert not manager.check_and_update_trailing_stops()
    notifier.send_message.assert_called_once()
    assert "update unconfirmed" in notifier.send_message.call_args.args[0]
    assert "chat_id" not in notifier.send_message.call_args.kwargs
    updates = manager.check_and_update_trailing_stops()
    assert updates[0]["new_tp"] is None and updates[0]["new_sl"] == 101
    assert [call.kwargs["order_id"] for call in client.edit_order.call_args_list] == [2,2]
    assert manager.state["BTCUSD"]["current_tp"] == 103
    msg = notifier.send_message.call_args
    assert msg.kwargs == {"chat_id":"guest"}
    assert "$101.00" in msg.args[0] and "$103.00" in msg.args[0] and "$104.00" not in msg.args[0]
    manager.state["BTCUSD"]["stage"] = 0
    manager.state["BTCUSD"]["current_sl"] = 99
    client.get_open_orders.return_value["result"][0]["stop_price"] = 102.5
    assert manager.check_and_update_trailing_stops() == []
    assert client.edit_order.call_count == 2

def test_card_counts_flat_separately_and_skips_small_simulation(monkeypatch):
    end = 200 * history.DAY
    monkeypatch.setattr(history, "_snapshots", {("ETHUSD",False):(end,None)})
    rows = [(end-i*history.DAY,r) for i,r in enumerate([1,-1,0,1],1)]
    monkeypatch.setattr(history, "report", lambda *args: history.summarize(rows,end))
    card = history.section(proposal())
    assert "Wins <b>2</b>" in card and "Losses <b>1</b>" in card and "1 flat" in card
    assert "50.0%" in card and "Need at least 12" in card


@pytest.mark.parametrize("volatile,expected", [(False, 100.6), (True, 100.4)])
def test_subscriber_levels_follow_fill_and_automated_stop(tmp_path, volatile, expected):
    from src.trailing_stop_manager import TrailingStopManager
    client, notifier = Mock(), Mock(chat_id="owner")
    notifier.subscriber_manager.get_active_subscribers.return_value = [
        dict(chat_id="owner"), dict(chat_id="guest"), dict(chat_id="guest")]
    manager = TrailingStopManager(client, notifier, str(tmp_path/"state.json"), Mock(), Mock())
    manager._is_market_highly_volatile = lambda state: volatile
    manager.get_wallet_metrics = lambda: {}
    manager.register_initial_trade("BTCUSD","buy",100,99,102,1,entry_order_id=1)
    notifier.send_message.assert_not_called()
    pos = dict(product_symbol="BTCUSD",product_id=1,size=1,entry_price=100,mark_price=100)
    client.get_positions.return_value = dict(success=True,result=[pos])
    client.get_open_orders.return_value = dict(success=True,result=[
        dict(product_id=1,id=2,stop_order_type="stop_loss_order",stop_price=99,side="sell",size=1,reduce_only=True,state="pending",order_type="market_order",stop_trigger_method="mark_price"),
        dict(product_id=1,id=3,stop_order_type="take_profit_order",stop_price=102,side="sell")])
    client.round_to_tick.side_effect = lambda symbol, price: price
    def edit(**kwargs):
        client.get_open_orders.return_value["result"][0]["stop_price"] = kwargs["stop_price"]
        return dict(success=True)
    client.edit_order.side_effect = edit
    manager.check_and_update_trailing_stops()
    manager.check_and_update_trailing_stops()
    assert notifier.send_message.call_count == 1
    msg = notifier.send_message.call_args
    assert msg.kwargs == {"chat_id":"guest"} and "$99.00" in msg.args[0]
    assert "Filled" in msg.args[0] and "contracts" not in msg.args[0]
    pos["mark_price"] = 101.7
    manager.check_and_update_trailing_stops()
    assert client.edit_order.call_args.kwargs["stop_price"] == expected
    assert f"${expected:.2f}" in notifier.send_message.call_args.args[0]


@pytest.mark.parametrize("second_approved", [True, False])
def test_two_asset_review_requires_separate_checks_and_skips_duplicates(second_approved):
    from multiagent_team.orchestrator import MultiAgentTradingOrchestrator as Bot
    bot = Bot.__new__(Bot)
    bot.client = demo()
    bot.telegram_bot = Mock(is_configured=True)
    bot.telegram_bot.request_trade_confirmation.side_effect = [True, second_approved]
    bot._screen_history = Mock(return_value={"passed":True})
    bot._evaluate_risk = Mock(side_effect=[
        dict(gate_decision="APPROVED",contracts=1,positions_at_sizing=positions)
        for positions in ([], [("BTCUSD",1)])])
    bot._fresh_safety = Mock(return_value=dict(passed=True,token="test"))
    bot._set_proposal_cooldown = Mock()
    bot.risk_gatekeeper, bot.portfolio_monitor = Mock(), Mock()
    bot.trailing_stop_manager, bot.telegram, bot.execution_agent = Mock(), Mock(), Mock()
    bot.execution_agent.execute_approved_trade.side_effect = [
        dict(success=True,trade_id=s,order_id=i) for i,s in enumerate(("BTCUSD","ETHUSD"),1)]
    result = bot._review_scan([dict(proposal(),symbol=s,confluence={}) for s in ("BTCUSD","BTCUSD","ETHUSD")],
                              {"symbols_data":{}}, {}, None, None)
    assert bot.telegram_bot.request_trade_confirmation.call_count == 2
    assert bot.execution_agent.execute_approved_trade.call_count == 1 + second_approved
    assert bot._fresh_safety.call_count == 3 + second_approved
    if not second_approved:
        assert result["symbol"] == "BTCUSD" and "executions" not in result
        return
    assert [x["symbol"] for x in result["executions"]] == ["BTCUSD","ETHUSD"]
    assert bot._screen_history.call_count == bot._evaluate_risk.call_count == 2
    prior = result["executions"][:1]
    assert not bot._accounts_for({}, prior)
    assert not bot._accounts_for(dict(positions_at_sizing=[("BTCUSD",-1)]), prior)
    assert bot._accounts_for(dict(positions_at_sizing=[("BTCUSD",1)]), prior)


def test_real_timeframes_on_both_cards_and_rollover():
    from src.trade_policy import current_trend
    from multiagent_team.orchestrator import MultiAgentTradingOrchestrator as Bot
    snapshot = {"15m":"BULLISH","1h":"BEARISH","4h":"NEUTRAL",
                "closes":{900:14400,3600:14400,14400:14400}}
    trade = proposal()
    Bot._attach_zones(trade, {"trend_snapshot": snapshot})
    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    for card in (bot.format_trade_proposal_card(trade),bot.format_subscriber_trade_proposal_card(trade)):
        assert "15m ↗ · 1h ↘ · 4h →" in card
    assert current_trend(snapshot, 15299.8)
    assert not current_trend(snapshot, 15300)
    assert not current_trend(snapshot, 14399)
    assert not current_trend({}, 14400)
