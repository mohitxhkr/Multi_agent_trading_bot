from unittest.mock import Mock
import pytest
from src.stop_verification import verify_edit
from src.delta_client import DeltaExchangeClient
from tests.test_restart_protection import market, positions


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("change", [{}, {"stop_price": 98}, {"state":"open"},
    {"unfilled_size":1}, {"side":"wrong"}, {"stop_trigger_method":"last_traded_price"},
    {"order_type":"limit_order"}, {"reduce_only":False}, {"product_id":99},
    {"id":9}, {"stop_price":"nan"}, {"stop_trigger_method":None}])
def test_exchange_readback(sign, change):
    c = Mock()
    row = dict(id=2, product_id=7, size=3, side="sell" if sign==1 else "buy",
               stop_price=100, stop_order_type="stop_loss_order", order_type="market_order",
               state="pending", stop_trigger_method="mark_price", reduce_only=True)
    row.update(change)
    c.get_open_orders.return_value = dict(success=True,result=[row])
    pos = dict(product_id=7, size=3*sign, entry_price=100, mark_price=100+sign)
    c.get_positions.return_value = dict(success=True,result=[pos])
    def check():
        return verify_edit(c, "ETHUSD", 7, 3*sign, 100, 2, 100)
    assert bool(check()) == bool(change)
    pos["mark_price"] = 100-sign
    assert check()
    c.get_open_orders.side_effect = TimeoutError
    assert check()


@pytest.mark.parametrize("sign", [1, -1])
def test_regular_crossed_stop_after_restart(market, sign):
    symbol, entry, risk, snapshot = market
    m, pos, orders, _ = snapshot(sign)
    orders[0]["stop_price"] = entry + sign*0.18*risk
    pos["mark_price"] = entry - sign*2*risk
    m._send_levels = Mock()
    m.check_and_update_trailing_stops()
    m.check_and_update_trailing_stops()
    m.telegram.send_message.assert_called_once()
    assert "STOP CROSSED" in m.telegram.send_message.call_args.args[0]
    assert "STOP CROSSED" in positions(m)
    m._send_levels.assert_not_called()
    m.client.edit_order.assert_not_called()


def test_accepted_but_unchanged_regular_stop(market):
    symbol, entry, risk, snapshot = market
    m, pos, orders, _ = snapshot(1)
    orders[0].update(state="pending", order_type="market_order", stop_trigger_method="mark_price")
    pos["mark_price"] = entry + 1.3*risk
    m._send_levels = Mock()
    assert not m.check_and_update_trailing_stops()
    assert m.state[symbol]["stage"] == 0
    assert "unverified" in m.telegram.send_message.call_args.args[0]
    m._send_levels.assert_not_called()


@pytest.mark.parametrize("symbol", ["BTCUSD","ETHUSD"])
@pytest.mark.parametrize("post", [True,False])
def test_future_bracket_omits_stop_limit(symbol, post):
    c = Mock()
    c.get_product_id.return_value = 42
    c.round_to_tick.side_effect = lambda _, p:p
    DeltaExchangeClient.place_bracket_order(c, symbol, 1, "buy", limit_price=100,
        stop_loss_price=99, take_profit_price=102, post_only=post)
    payload = c._request.call_args.kwargs["payload"]
    assert "bracket_stop_loss_limit_price" not in payload
    assert payload["bracket_stop_trigger_method"] == "mark_price"
    assert float(payload["bracket_stop_loss_price"]) == 99
