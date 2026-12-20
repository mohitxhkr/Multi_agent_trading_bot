"""Owner alerts use mocked snapshots and a bounded monitor loop, never real orders."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from . import alerts as a, demo as d


@pytest.fixture(params=["BTCUSD", "ETHUSD"])
def monitor_case(request, monkeypatch):
    symbol = request.param
    client = Mock(environment="testnet_india", base_url="https://cdn-ind.testnet.deltaex.org")
    client.get_positions.return_value = dict(success=True, result=[])
    client._request.return_value = dict(success=True, result=[])
    o = SimpleNamespace(client=client, trailing_stop_manager=Mock(demo_brackets={}))
    monkeypatch.setattr(a, "STATUS", {})
    sent = []
    monkeypatch.setattr(a, "notify_owner", lambda o, gate, text: sent.append(text))

    def run(polls):
        wake = Mock()
        wake.wait.side_effect = [False]*(polls-1) + [StopIteration]
        with pytest.raises(StopIteration):
            a.monitor(o, Mock(), wake, symbol)
        return [call.args[0] for call in wake.wait.call_args_list]

    return symbol, client, sent, run


def test_recovered_reads_are_silent_and_reset_counter(monitor_case):
    symbol, c, sent, run = monitor_case
    good = dict(success=True, result=[])
    c.get_positions.side_effect = [good, TimeoutError(), {"success": False}, good, TimeoutError(), good]
    assert run(6) == [60, 2, 4, 60, 2, 60]
    assert sent == [] and a.snapshot()["monitor_"+symbol] == "flat"


def test_outage_warns_once_with_backoff_and_no_recovery_spam(monitor_case):
    symbol, c, sent, run = monitor_case
    c._request.side_effect = [TimeoutError()]*5 + [dict(success=True, result=[])]
    assert run(6) == [2, 4, 30, 30, 60, 60]
    assert len(sent) == 1 and symbol in sent[0] and "3 attempts" in sent[0]


def test_flapping_outage_respects_cooldown(monitor_case):
    symbol, c, sent, run = monitor_case
    good = dict(success=True, result=[])
    c._request.side_effect = [TimeoutError()]*3 + [good] + [TimeoutError()]*3 + [good]
    assert run(8) == [2, 4, 30, 60, 2, 4, 30, 60]
    assert len(sent) == 1 and "3 attempts" in sent[0]


@pytest.mark.parametrize("size", [-17, 17])
def test_regular_stop_coverage_and_rearming(monitor_case, size):
    symbol, c, sent, run = monitor_case
    c.get_positions.return_value["result"] = [dict(product_symbol=symbol, size=size, product_id=84)]
    stop = dict(product_id=84, size=17, side="sell" if size>0 else "buy",
                stop_price=100, stop_order_type="stop_loss_order", bracket_order=True)
    invalid = [dict(stop, product_id=123), dict(stop, side="buy" if size>0 else "sell"),
               dict(stop, stop_order_type="take_profit_order", order_type="stop_market_order"),
               dict(stop, unfilled_size=16)]
    c._request.side_effect = [dict(success=True, result=rows) for rows in
                              [invalid, [], [stop], [dict(stop, stop_price=0)]]]
    assert run(4) == [5, 5, 60, 5]
    assert len(sent) == 3 and symbol in sent[0] and "protective stop" in sent[0]
    assert "Checks complete" in sent[1] and "protective stop" in sent[2]
    assert all(call.args[0]=="GET" for call in c._request.call_args_list)


def test_missing_stop_warns_before_fill_history_read(monitor_case):
    symbol, c, sent, run = monitor_case
    c.get_positions.return_value["result"] = [dict(product_symbol=symbol, size=1)]
    c.get_fills.side_effect = TimeoutError()
    assert run(1) == [2]
    assert len(sent) == 1 and "protective stop" in sent[0]


def test_unconfirmed_exit_warns_without_fast_order_retry(monitor_case, monkeypatch):
    symbol, c, sent, run = monitor_case
    c.get_positions.return_value["result"] = [dict(product_symbol=symbol, product_id=84, size=-1, entry_price=100)]
    c.get_product_id.return_value = 84
    monkeypatch.setattr(d, "owned_position", lambda *args: dict(
        cid="sc29"+symbol+"1700000100", protected=False, qty=1, sign=-1, side="sell"))
    c._request.side_effect = [dict(success=True, result=[]), TimeoutError()]
    assert run(1) == [5]
    assert len(sent) == 2 and "protective stop" in sent[0] and "exit unverified" in sent[1]
    assert c._request.call_count == 2 and c._request.call_args.kwargs["single_attempt"]
    assert c._request.call_args.kwargs["payload"]["reduce_only"]


def test_owner_only_notification_retries_missing_message_id(monkeypatch):
    from src.trailing_stop_manager import TrailingStopManager
    bot = Mock(chat_id="123", is_configured=True)
    bot.send_message.side_effect = [None, 123]
    manager = object.__new__(TrailingStopManager)
    manager._alerts = []
    monkeypatch.setattr(a.threading, "Thread", lambda target, **kw: SimpleNamespace(start=target))
    a.notify_owner(SimpleNamespace(trailing_stop_manager=manager), a.Gate(bot), "test")
    assert len(manager._alerts) == 1
    assert bot.send_message.call_args.kwargs["chat_id"] == "123"
    bot.broadcast_signal.assert_not_called()


def test_cancel_failure_is_immediate(monitor_case):
    symbol, c, sent, run = monitor_case
    c.get_product_id.return_value = 84
    c._request.return_value["result"] = [dict(
        product_id=84, id=1, side="sell", client_order_id="sc29"+symbol+"1700000100")]
    c.cancel_order.side_effect = TimeoutError()
    assert run(1) == [5]
    c.cancel_order.assert_called_once_with(symbol, 1)
    assert len(sent) == 1 and "cancellation unverified" in sent[0]


def test_incomplete_order_page_is_unknown_not_missing_stop(monitor_case):
    symbol, c, sent, run = monitor_case
    c.get_positions.return_value["result"] = [dict(product_symbol=symbol, size=17, product_id=84)]
    stop = dict(product_id=84, size=17, side="sell", stop_price=100,
                stop_order_type="stop_loss_order", reduce_only=True)
    c._request.side_effect = [dict(success=True, result=[{}]*100), dict(success=True, result=[stop])]
    assert run(2) == [2, 60]
    assert not sent
