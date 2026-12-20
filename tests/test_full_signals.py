import time
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from multiagent_team.orchestrator import MultiAgentTradingOrchestrator
from src.telegram_bot import TelegramConfirmationBot
from src.telegram_subscriber_manager import TelegramSubscriberManager
from tests.candle_fixtures import trend_snapshot
from tests.test_regular_demo_policy import demo, proposal
from paper_scalp.test_alerts import case
from paper_scalp import alerts, demo as scalp


@pytest.mark.parametrize("is_scalp",[False,True])
def test_signal_delivery(monkeypatch,tmp_path,is_scalp):
    monkeypatch.setattr(TelegramConfirmationBot,"_sync_update_offset",lambda self:None)
    bot=TelegramConfirmationBot(bot_token="test:offline",chat_id="123")
    bot.send_message=Mock(return_value=2)
    monkeypatch.setattr("src.telegram_bot.threading.Thread",lambda target,**kw:SimpleNamespace(start=target))
    monkeypatch.setenv("TELEGRAM_SUBSCRIBER_CHAT_IDS","123,456; 456 789")
    monkeypatch.setenv("TELEGRAM_CHANNEL_ID","-100")
    mgr=bot.subscriber_manager=TelegramSubscriberManager(str(tmp_path/"subs.json"))
    mgr._use_env_subscribers=True
    mgr.unregister_subscriber("789")
    trade=dict(proposal(),contracts=17,trade_id="private-id")
    if is_scalp:
        trade["scalp_history"]={"passed":True}
    assert bot.portfolio_signal(trade)
    assert not bot.portfolio_signal(trade)
    assert sorted(c.kwargs["chat_id"] for c in bot.send_message.call_args_list)==["-100","123","456"]
    for call in bot.send_message.call_args_list:
        assert not call.kwargs.get("reply_markup")
        assert "Portfolio full — no paper order placed." in call.args[0]
        assert all(x not in call.args[0] for x in ["private-id","contracts","25x","Approve","Automatic trailing"])
    assert not bot._active_trade_confirmations
    assert "2/2" in bot._last_signal_delivery


def test_regular_full_after_market_checks(monkeypatch):
    client=demo()
    client._request.return_value=dict(success=True,result=[])
    client.get_positions.return_value=dict(success=True,result=[dict(product_symbol=s,size=1) for s in ("BTCUSD","ETHUSD")])
    o=MultiAgentTradingOrchestrator(client=client,interactive=False)
    o.telegram_bot=Mock()
    o.risk_gatekeeper.last_trade_time["ETHUSD"]=time.time()
    trade=dict(proposal(),trend_snapshot=trend_snapshot("BULLISH"),time_machine=dict(passed=True,policy="REGULAR_DEMO",verdict="CAUTION"))
    for bad in [dict(atr_14=10),dict(take_profit_price=101),dict(spread_pct=1),dict(time_machine=dict(passed=False)),dict(order_flow_profile={"order_book_imbalance":{"obi_ratio":-.9}})]:
        assert o._evaluate_risk(dict(trade,**bad),{})["gate_decision"]=="REJECTED"
    o.telegram_bot.portfolio_signal.assert_not_called()
    assert o._evaluate_risk(trade,{})["gate_decision"]=="SIGNAL_ONLY"
    o.telegram_bot.portfolio_signal.assert_called_once()
    o.telegram_bot.request_trade_confirmation.assert_not_called()
    client.get_wallet_balances.assert_not_called()


def test_full_scalp_no_approval(case,monkeypatch):
    o,t=case
    end=t["signal_end"]
    o.client.get_positions.return_value=dict(success=True,result=[dict(product_symbol=s,size=1) for s in ("BTCUSD","ETHUSD")])
    monkeypatch.setattr(alerts,"signal",lambda *args:dict(kind="regime_short",sign=-1,signal=end,sideways=True,atr=100))
    monkeypatch.setattr(alerts,"candles",lambda *args:dict(c=[47000],v=[5]))
    monkeypatch.setattr(alerts,"delayed_limit",lambda *args:47010)
    monkeypatch.setattr(alerts.time,"time",lambda:end+65)
    monkeypatch.setattr(scalp,"market_checks",Mock())
    monkeypatch.setattr(alerts,"qualify",Mock())
    with pytest.raises(scalp.Blocked,match="read-only"):
        alerts.candidate(o,"BTCUSD",end)
    alerts.qualify.assert_called_once()
    scalp.market_checks.assert_called_once()
    o.telegram_bot.portfolio_signal.assert_called_once()
    o.client.set_leverage.assert_not_called()
    o.time_machine.simulate_demo_scalp.return_value=dict(passed=False)
    alerts.qualify.side_effect=scalp.Blocked("TIME_MACHINE_VETO")
    with pytest.raises(scalp.Blocked,match="TIME_MACHINE_VETO"):
        alerts.candidate(o,"BTCUSD",end)
    o.telegram_bot.portfolio_signal.assert_called_once()


@pytest.mark.parametrize("raw", ["456", "TELEGRAM_SUBSCRIBER_CHAT_IDS=456", '["456","456"]'])
def test_render_secret_signal_delivery(monkeypatch, tmp_path, raw):
    from src import telegram_subscriber_manager as subs
    path = tmp_path / "TELEGRAM_SUBSCRIBER_CHAT_IDS"
    path.write_text(raw, encoding="utf-8-sig")
    monkeypatch.setattr(subs, "SUBSCRIBER_SECRET", path)
    monkeypatch.setenv("RENDER_GIT_COMMIT", "test")
    monkeypatch.delenv("TELEGRAM_CHANNEL_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_SUBSCRIBER_CHAT_IDS", raising=False)
    mgr = TelegramSubscriberManager(str(tmp_path/"subs.json"))
    mgr._use_env_subscribers = True
    def ids():
        return [r["chat_id"] for r in mgr.get_active_subscribers(topic="levels")]
    assert ids() == ["456"]
    monkeypatch.setenv("TELEGRAM_SUBSCRIBER_CHAT_IDS", "789")
    assert ids() == ["789"]
    monkeypatch.delenv("TELEGRAM_SUBSCRIBER_CHAT_IDS")
    assert mgr.unregister_subscriber("456")
    assert ids() == []
    path.write_text("123", encoding="utf8")
    assert ids() == ["123"]
    monkeypatch.delenv("RENDER_GIT_COMMIT")
    assert ids() == []


@pytest.mark.parametrize("owner,plural,reason", [
    ("", "123", "rename TELEGRAM_CHAT_IDS"),
    ("", "", "set TELEGRAM_CHAT_ID"),
    ("123,456", "", "one positive private"),
    ("-123", "", "one positive private"),
    ("0", "", "one positive private"),
    ("123", "", "TELEGRAM_BOT_TOKEN"),
])
def test_scalp_config_diagnostics(monkeypatch, owner, plural, reason):
    monkeypatch.setenv("TELEGRAM_CHAT_IDS", plural)
    monkeypatch.setenv("TELEGRAM_SUBSCRIBER_CHAT_IDS", "456")
    with pytest.raises(scalp.Blocked, match=reason):
        alerts.Gate(SimpleNamespace(chat_id=owner, is_configured=False))
    gate = alerts.Gate(SimpleNamespace(chat_id="123", is_configured=True))
    assert gate.callback({"data":"sc29:yes:sample","from":{"id":456},
                          "message":{"chat":{"id":456}}}) == "Unauthorized"
