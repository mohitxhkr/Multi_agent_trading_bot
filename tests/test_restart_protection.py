"""Replay a Render restart using exchange snapshots only. No network or accounts."""
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from paper_scalp import demo
from src.position_snapshot import trailing_summary
from src.telegram_bot import TelegramConfirmationBot
from src.trailing_stop_manager import TrailingStopManager


@pytest.fixture(params=[("BTCUSD",84,46343.50,203.60), ("ETHUSD",1699,1700,6)])
def market(request, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    symbol, pid, entry, risk = request.param
    def snapshot(sign, qty=17):
        client = Mock(environment="testnet_india",base_url="https://cdn-ind.testnet.deltaex.org")
        client.get_product_id.return_value = pid
        manager = TrailingStopManager(client, Mock(), str(tmp_path/"empty.json"))
        manager.demo_brackets = {}
        manager._is_market_highly_volatile = lambda _: False
        manager.get_wallet_metrics = lambda: {}
        side = "buy" if sign > 0 else "sell"
        stop, target = entry-sign*risk, entry+sign*2*risk
        if symbol=="BTCUSD" and sign<0 and qty==17:
            target=45913.50
        pos = dict(product_symbol=symbol, product_id=pid, size=qty*sign,
                   entry_price=entry, mark_price=entry, margin="31.51", unrealized_pnl="-3.20")
        client.get_positions.return_value = dict(success=True,result=[pos])
        children=[dict(id=i,product_id=pid,side="sell" if sign>0 else "buy",size=qty,
                       reduce_only=True,stop_order_type=k,stop_price=p)
                  for i,(k,p) in enumerate([("stop_loss_order",stop),("take_profit_order",target)],1)]
        children[0].update(state="pending",order_type="market_order",stop_trigger_method="mark_price")
        client.get_open_orders.return_value = dict(success=True,result=children)
        fill = dict(id=1,order_id=12,product_id=pid,product_symbol=symbol,side=side,size=qty,price=entry,
                    created_at=demo.datetime.fromtimestamp(time.time()-90).astimezone().isoformat())
        client.get_fills.return_value = dict(success=True,result=[fill])
        order = dict(id=12,product_id=pid,side=side,size=qty,client_order_id=f"cl_{symbol}_{side}_123",
                     bracket_stop_loss_price=stop,bracket_take_profit_price=target)
        client.get_order_history.return_value = dict(success=True,result=[order])
        client.round_to_tick.side_effect = lambda _, price: round(price,2)
        client.edit_order.return_value = dict(success=True)
        return manager, pos, children, order
    return symbol, entry, risk, snapshot


@pytest.mark.parametrize("sign",[1,-1])
def test_tight_stop_without_history_and_old_state(market, sign):
    symbol, entry, risk, snapshot = market
    m, pos, children, _ = snapshot(sign)
    c = m.client
    c.get_fills.return_value = {"success":False}
    m.state[symbol] = dict(entry_price=entry,initial_sl=children[0]["stop_price"],risk_per_unit=.015*entry)
    pos["mark_price"] = entry+sign*1.19*risk
    m.check_and_update_trailing_stops()
    c.edit_order.assert_not_called()
    assert m.state[symbol]["risk_per_unit"] == pytest.approx(risk)
    assert m.state[symbol]["risk_source"] == "exchange stop"
    if symbol=="BTCUSD" and sign<0:
        assert "46,099.18" in trailing_summary(m,pos)
    pos["mark_price"] = entry+sign*1.21*risk
    m.check_and_update_trailing_stops()
    assert sign*(c.edit_order.call_args.kwargs["stop_price"]-entry)>0
    c.get_fills.assert_called_once()


@pytest.mark.parametrize("sign",[1,-1])
def test_restarted_after_stop_moved_keeps_original_risk(market,sign):
    symbol, entry, risk, snapshot = market
    m,pos,children,_ = snapshot(sign)
    c=m.client
    children[0]["stop_price"]=entry+sign*.6*risk
    pos["mark_price"]=entry+sign*1.35*risk
    m.check_and_update_trailing_stops()
    assert m.state[symbol]["risk_per_unit"]==pytest.approx(risk)
    c.edit_order.assert_not_called()
    pos["mark_price"]=entry+sign*1.95*risk
    m.check_and_update_trailing_stops()
    assert c.edit_order.call_args.kwargs["order_id"]==2
    children[1]["stop_price"]=c.edit_order.call_args.kwargs["stop_price"]
    pos["mark_price"]=entry+sign*2.1*risk
    m.check_and_update_trailing_stops()
    assert c.edit_order.call_args.kwargs["stop_price"]==pytest.approx(entry+sign*risk)


def test_wrong_fill_cannot_redefine_risk_and_late_history_recovers(market):
    symbol, entry, risk, snapshot = market
    m,pos,children,_=snapshot(1)
    children[0]["stop_price"]=entry+.35*risk
    pos["mark_price"]=entry+1.7*risk
    fill=m.client.get_fills.return_value["result"][0]
    fill["price"]=entry+10
    m.check_and_update_trailing_stops()
    assert "paused" in trailing_summary(m,pos)
    m.client.edit_order.assert_not_called()
    fill["price"]=entry
    m.state[symbol]["next_recovery"]=0
    m.check_and_update_trailing_stops()
    assert m.client.edit_order.call_args.kwargs["stop_price"]==pytest.approx(entry+.6*risk)


@pytest.mark.parametrize("sign",[1,-1])
def test_scalp_restart_with_exchange_bracket_and_no_local_intent(market,sign,monkeypatch):
    symbol, entry, risk, snapshot=market
    m,pos,children,order=snapshot(sign,1)
    def edit(**kwargs):
        children[0]["stop_price"] = kwargs["stop_price"]
        return dict(success=True)
    m.client.edit_order.side_effect = edit
    order["client_order_id"]=f"sc29{symbol}{int(time.time())-100}"
    children[0]["stop_price"]=entry+sign*.35*risk
    pos["mark_price"]=entry+sign*1.7*risk
    monkeypatch.setattr(demo,"orders",lambda _:children)
    o=SimpleNamespace(client=m.client,trailing_stop_manager=m)
    assert "protected" in demo.reconcile(o,symbol)
    assert m.client.edit_order.call_args.kwargs["stop_price"]==pytest.approx(entry+sign*.6*risk)
    assert "SC29 entry" in trailing_summary(m,pos)
    m.check_and_update_trailing_stops()
    m.client.edit_order.assert_called_once()
    m.client._request.assert_not_called()


def positions(m):
    bot=TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    bot.chat_id="owner"
    bot.send_message=Mock()
    bot._handle_command("/positions",SimpleNamespace(client=m.client,trailing_stop_manager=m))
    return bot.send_message.call_args.args[0]


@pytest.mark.parametrize("qty",[1,17])
def test_positions_uses_exchange_leverage_and_margin(market,qty):
    symbol, _, _, snapshot=market
    m,pos,_,_=snapshot(-1,qty)
    pos["leverage"]="12.5"
    text=positions(m)
    assert "12.5x position" in text and "$31.51" in text and "-10.16%" in text
    m.client._request.assert_not_called()
    del pos["leverage"]
    m.client._request.return_value=dict(success=True,result={"leverage":"25"})
    assert "25x order setting" in positions(m)
    m.client._request.assert_called_once_with("GET",f"/v2/products/{pos['product_id']}/orders/leverage",authenticated=True)
    m.client._request.side_effect=TimeoutError()
    pos.pop("margin")
    text=positions(m)
    assert "Leverage unavailable" in text and "Margin unavailable" in text and "%" not in text
    m.client.get_open_orders.assert_called_with(include_pending=True)


def test_partial_protection_and_reported_effective_leverage(market):
    symbol, entry, _, snapshot=market
    m,pos,children,_=snapshot(-1)
    pos["product"]={"contract_value":.001}
    children[0]["size"]=10
    m.client._request.return_value={"success":False}
    text=positions(m)
    assert f"{entry*17*.001/31.51:.2f}x effective at entry" in text
    assert "10/17" in text and "17/17" in text
    assert "50x Isolated" not in text


def test_fill_notification_does_not_use_requested_leverage(market):
    symbol, entry, risk, snapshot=market
    m,pos,_,_=snapshot(1)
    m.register_initial_trade(symbol,"buy",entry,entry-risk,entry+2*risk,17,leverage=25)
    pos["leverage"]=13
    m.check_and_update_trailing_stops()
    assert m.telegram.notify_order_filled.call_args.kwargs["leverage"]==13
    assert m.telegram.notify_order_filled.call_args.kwargs["leverage_source"]=="position"


def test_split_entry_recovers_on_late_read_without_loosening(market):
    symbol, entry, risk, snapshot=market
    m,pos,children,_=snapshot(-1)
    pos["mark_price"]=entry-1.3*risk
    children[0]["stop_price"]=entry-.6*risk
    fill=m.client.get_fills.return_value["result"][0]
    m.client.get_fills.side_effect=[TimeoutError(),dict(success=True,result=[dict(fill,size=9),dict(fill,id=2,size=8)])]
    m.check_and_update_trailing_stops()
    m.state[symbol]["next_recovery"]=0
    m.check_and_update_trailing_stops()
    assert m.state[symbol]["risk_per_unit"]==pytest.approx(risk)
    m.client.edit_order.assert_not_called()


@pytest.mark.parametrize("child", [1, 2])
@pytest.mark.parametrize("known", [True, False])
def test_recovered_close_alert_once(market, child, known, monkeypatch):
    symbol, entry, risk, snapshot = market
    m, pos, children, _ = snapshot(1)
    m._send_levels = Mock()
    c = m.client
    if not known:
        c.get_order_history.return_value = {"success": False}
    m.check_and_update_trailing_stops()
    m._send_levels.assert_not_called()
    c.get_positions.return_value = dict(success=True, result=[])
    fill = c.get_fills.return_value["result"][0]
    fill["commission"] = 0.1
    exit_fill = dict(fill, id=2, side="sell", order_id=child, created_at=time.time(),
                     price=children[child-1]["stop_price"], size=1)
    c.get_fills.return_value["result"].append(exit_fill)
    c.get_funding_cost.return_value = 0
    m.learner = Mock()
    monkeypatch.setattr("src.journal.record_trade_exit", Mock())
    m.check_and_update_trailing_stops()
    m._send_levels.assert_not_called()
    exit_fill["size"] = 17
    m.check_and_update_trailing_stops()
    m.check_and_update_trailing_stops()
    m._send_levels.assert_called_once()
    text = m._send_levels.call_args.args[0].lower()
    assert ("stop loss" if child == 1 else "take profit") in text
    assert "p&amp;l" not in text
    assert symbol not in m.state
    c.cancel_order.assert_not_called()
    if known:
        (m.telegram.notify_stop_loss_hit if child == 1 else m.telegram.notify_take_profit_hit).assert_called_once()
    else:
        assert "filled" in m.telegram.send_message.call_args.args[0]
        m.learner.reflect_and_learn.assert_not_called()


@pytest.mark.parametrize("child", [1, 2])
def test_scalp_recovered_without_learning_invented_context(market, child, monkeypatch):
    symbol, entry, risk, snapshot = market
    m, pos, children, _ = snapshot(-1, 1)
    c = m.client
    o = SimpleNamespace(client=c, trailing_stop_manager=m, adaptive_learner=Mock())
    info = dict(cid="sc29"+symbol+"1234567890", qty=1, side="sell", sign=-1, price=entry,
                initial_stop=entry+risk, stop=entry+risk, target=entry-2*risk, protected=True,
                deadline=time.time()+200, sl_id=1, tp_id=2, entry_order_ids=["12"])
    monkeypatch.setattr(demo, "owned_position", lambda *a: info)
    monkeypatch.setattr(demo, "orders", lambda c: children)
    monkeypatch.setattr(demo, "positions", lambda c: [pos])
    demo.reconcile(o, symbol)
    m._send_levels = Mock()
    fill = c.get_fills.return_value["result"][0]
    fill["commission"] = 0.01
    c.get_fills.return_value["result"].append(dict(fill, id=2, side="buy", order_id=child,
                                                 created_at=time.time(), price=children[child-1]["stop_price"]))
    c.get_funding_cost.return_value = 0
    demo.learn_closed_scalp(o, symbol)
    demo.learn_closed_scalp(o, symbol)
    m._send_levels.assert_called_once()
    label = "Stop loss filled" if child == 1 else "Take profit filled"
    assert label in m._send_levels.call_args.args[0]
    assert label in m.telegram.send_message.call_args.args[0]
    o.adaptive_learner.ingest_trade_record.assert_not_called()
