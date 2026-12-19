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
    assert result["expected_value_r"] < -1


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
        assert "90d · 90 trades" in text and "180d · 100 trades" in text
        assert "Monte Carlo" in text and "1000 paths" in text
    assert trade==proposal()
