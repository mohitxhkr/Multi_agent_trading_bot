import time
from unittest.mock import Mock, patch
from types import SimpleNamespace

import pytest

from multiagent_team.adaptive_learning import AdaptiveLearningEngine
from paper_scalp.demo import learn_closed_scalp
from src.trailing_stop_manager import TrailingStopManager
from src.telegram_notifier import TelegramNotifier


def manager(tmp_path):
    client = Mock()
    telegram = TelegramNotifier.__new__(TelegramNotifier)
    telegram.chat_id = "owner"
    telegram.subscriber_manager = None
    telegram.send_message = Mock(return_value=True)
    learner = AdaptiveLearningEngine(*(str(tmp_path/name) for name in ("memory","config","trades")))
    m = TrailingStopManager(client, telegram, str(tmp_path/"state"), Mock(), learner)
    m.get_wallet_metrics = lambda: {}
    return m


@pytest.mark.parametrize("symbol,sign", [("BTCUSD", 1), ("ETHUSD", -1)])
def test_trail_uses_execution_mark_and_retries_only_alert(tmp_path, symbol, sign):
    m = manager(tmp_path)
    c = m.client
    m._is_market_highly_volatile = lambda _: False
    m.register_initial_trade(symbol, "buy" if sign > 0 else "sell",100,100-sign,100+2*sign,1)
    m.state[symbol]["fill_notified"] = True
    c.get_positions.return_value = dict(success=True,result=[dict(product_symbol=symbol,
        product_id=1,size=sign,entry_price=100,mark_price=None)])
    mark = 100+1.7*sign
    c.get_ticker.return_value = dict(success=True,result=dict(timestamp=time.time(),
        mark_price=mark,bid=mark-.01,ask=mark+.01))
    c.get_open_orders.return_value = dict(success=True,result=[
        dict(product_id=1,id=2,stop_order_type="stop_loss_order",stop_price=100-sign,side="sell" if sign>0 else "buy",size=1,reduce_only=True,state="pending",order_type="market_order",stop_trigger_method="mark_price"),
        dict(product_id=1,id=3,stop_order_type="take_profit_order",stop_price=100+2*sign)])
    c.round_to_tick.side_effect = lambda _,p:p
    def edit(**kw):
        c.get_open_orders.return_value["result"][0]["stop_price"] = kw["stop_price"]
        c.get_positions.return_value["result"][0]["mark_price"] = mark
        return dict(success=True)
    c.edit_order.side_effect = edit
    m.telegram.send_message.side_effect = [False,True]
    assert m.check_and_update_trailing_stops()[0]["new_sl"] == pytest.approx(100+.6*sign)
    c.get_ticker.assert_called_once_with(symbol,use_execution_venue=True)
    assert c.get_open_orders.call_count == 2
    assert not m.check_and_update_trailing_stops()
    c.edit_order.assert_called_once()
    assert m.telegram.send_message.call_count == 2
    assert "[TRAILING STOP ACTIVE]" in m.telegram.send_message.call_args.args[0]


@pytest.mark.parametrize("scalp", [False,True])
def test_profit_booking_and_verified_learning(tmp_path, scalp):
    m = manager(tmp_path)
    c = m.client
    c.get_positions.return_value = dict(success=True,result=[])
    now = time.time()
    fill = dict(product_symbol="ETHUSD",size=1,commission=.01)
    c.get_fills.return_value = dict(success=True,result=[
        dict(fill,id=1,order_id=10,side="sell",price=2000,created_at=now-80),
        dict(fill,id=2,order_id=20,side="buy",price=1960,created_at=now-10)])
    c.get_funding_cost.return_value = 0
    if scalp:
        intent = dict(cid="sc29ETHUSD1234567890",strategy="SC29 trend",entry_order_ids=["10"],
                      side="sell",opened_contracts=1,last_seen=now,contract_value=.01,
                      initial_sl=2020,initial_tp=1960,rank=70,tp_id=20)
        o = SimpleNamespace(client=c,adaptive_learner=m.learner,trailing_stop_manager=m,
                            _scalp_intents={"ETHUSD":intent})
        learn_closed_scalp(o,"ETHUSD")
        learn_closed_scalp(o,"ETHUSD")
    else:
        m.register_initial_trade("ETHUSD","sell",2000,2020,1960,1,trade_id="test",
            entry_order_id=10,tp_order_id=20,trade_context=dict(contract_value=.01,strategy="Momentum"))
        m.telegram.send_message.side_effect = [RuntimeError("offline"),True,True]
        with patch("src.journal.record_trade_exit"), patch("src.journal.get_performance_summary",return_value={}):
            m.check_and_update_trailing_stops()
            m.check_and_update_trailing_stops()
        m.risk_manager.record_trade_outcome.assert_called_once()
    assert len(m.learner.verified_trades)==1
    assert m.learner.verified_trades[0]["net_pnl_usd"] == pytest.approx(.38)
    messages = [call.args[0].lower() for call in m.telegram.send_message.call_args_list]
    assert any("profit" in msg and "0.38" in msg for msg in messages)
    assert sum("adaptive learning" in msg for msg in messages) == 1
    assert len(messages) == (1 if scalp else 3)


@pytest.mark.parametrize("symbol,sign", [("BTCUSD",1), ("ETHUSD",-1)])
def test_regular_confirmed_progressive_targets(tmp_path,symbol,sign):
    m = manager(tmp_path)
    m._is_market_highly_volatile = lambda _:False
    c = m.client
    m.register_initial_trade(symbol,"buy" if sign==1 else "sell",100,100-sign,100+2*sign,1,
                             entry_order_id=9,sl_order_id=1,tp_order_id=2)
    m.state[symbol]["fill_notified"] = True
    pos=dict(product_symbol=symbol,product_id=1,size=sign,entry_price=100)
    c.get_positions.return_value= dict(success=True,result=[pos])
    children=[dict(product_id=1,id=i,side="sell" if sign==1 else "buy",size=1,reduce_only=True,
                   stop_order_type=k,stop_price=p) for i,(k,p) in enumerate(
                   [("stop_loss_order",100-sign),("take_profit_order",100+2*sign)],1)]
    c.get_open_orders.return_value=dict(success=True,result=children)
    c.round_to_tick.side_effect=lambda _,p:p
    def edit(**kw):
        children[kw["order_id"]-1]["stop_price"]=kw["stop_price"]
        return {"success":True}
    children[0].update(state="pending",order_type="market_order",stop_trigger_method="mark_price")
    c.edit_order.side_effect=edit
    def poll(r):
        pos["mark_price"]=100+sign*r
        m.check_and_update_trailing_stops()
    poll(1.65)
    for rung in range(2,6):
        poll(rung-.1)
        assert children[1]["stop_price"] == 100+sign*(rung+1)
        assert m.state[symbol]["current_tp"] == 100+sign*rung
        poll(rung)
        assert m.state[symbol]["current_tp"] == 100+sign*(rung+1)
        assert children[0]["stop_price"] == 100+sign*(rung-1)
    poll(4.75)
    assert c.edit_order.call_count==9


@pytest.mark.parametrize("stage,volatile,lock,label", [
    (1, True, -.15, "VOLATILITY BUFFER ACTIVE"),
    (1, False, .2, "FEE-SHIELDED BREAKEVEN ACTIVE"),
    (2, True, .4, "TRAILING STOP ACTIVE"),
    (3, False, 1, "1:2 ACHIEVED"),
    (4, True, 2, "1:3 ACHIEVED"),
    (5, False, 3, "1:4 ACHIEVED"),
    (6, False, 4, "RUNNER TRAILING"),
])
def test_classic_alerts(stage, volatile, lock, label):
    from src.trade_alert_cards import trailing_cards
    owner, reader = trailing_cards("BTCUSD","sell",100,100-lock,90,1,94,volatile,stage)
    assert label in owner
    assert "TRAILING SL UPDATE" in reader and "read only" in reader
    assert ("Volatility Buffer Mode" in reader) == volatile
    for msg in (owner,reader):
        assert f"${100-lock:.2f}" in msg and "$90.00" in msg
        assert "guaranteed" not in msg.lower()
