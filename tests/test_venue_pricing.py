"""Offline regressions for production market data with India demo execution."""

import time
from unittest.mock import Mock, patch

import pytest

from multiagent_team.data_validator import MarketDataValidator
from multiagent_team.orchestrator import MultiAgentTradingOrchestrator
from multiagent_team.time_machine_agent import TimeMachineAgent
from multiagent_team.venue_pricing import demo_execution_plan
from scripts.audit_trade_selection import candles
from src.delta_client import DeltaExchangeClient
from src.telegram_bot import TelegramConfirmationBot


def product(symbol, interval, tick="0.0001"):
    return dict(symbol=symbol, tick_size=tick, contract_value="1", taker_commission_rate="0.0005",
                product_specs={"rate_exchange_interval": interval})


def venues(symbol="SOLUSD"):
    client = DeltaExchangeClient(base_url=DeltaExchangeClient.ENV_URLS["testnet_india"])
    client.market_data_base_url = client.ENV_URLS["india"]
    client._products_cache = {symbol: product(symbol, 28800)}
    client._cache_timestamp = time.time()
    client._request = Mock(side_effect=AssertionError("Unexpected API call"))
    return client


def test_market_product_cache_never_changes_execution_contract():
    client = venues("PAXGUSD")
    actual = product("PAXGUSD", 14400)
    client._request = Mock(return_value={"success": True, "result": actual})
    assert client.get_market_product_info("PAXG") == actual
    assert client.get_market_product_info("PAXGUSD") == actual
    client._request.assert_called_once_with("GET", "/v2/products/PAXGUSD", authenticated=False,
                                            base_url_override=client.ENV_URLS["india"])
    assert client.get_product_info("PAXGUSD")["product_specs"]["rate_exchange_interval"] == 28800
    client.market_data_base_url = client.base_url
    assert client.get_market_product_info("PAXGUSD") == client.get_product_info("PAXGUSD")


@pytest.mark.parametrize("response", [{"success": False},
                                      {"success": True, "result": product("XAUTUSD", 14400)}])
def test_missing_or_wrong_market_contract_cannot_fall_back_to_demo(response):
    client = venues("PAXGUSD")
    client._request = Mock(return_value=response)
    machine = TimeMachineAgent(client, lookback_candles=100)
    setup = dict(signal("buy"), symbol="PAXGUSD")
    result = machine.simulate_setup(setup, candles(100), product=client.get_product_info("PAXGUSD"))
    assert not result["passed"] and result["verdict"] == "INSUFFICIENT_DATA"


def test_live_replay_uses_four_hour_paxg_schedule():
    client = venues("PAXGUSD")
    client._request = Mock(return_value={"success": True, "result": product("PAXGUSD", 14400)})
    client.get_funding_history = Mock(return_value={14400 * 103: .005})
    machine = TimeMachineAgent(client, lookback_candles=100, max_simulation_bars=2)
    bars = candles(100, start=14400 * 101)
    with patch.object(machine, "_matches_historical_strategy", side_effect=lambda **kw: kw["i"] == 30):
        r = machine.simulate_setup(dict(signal("buy"), symbol="PAXGUSD", atr_14=0), bars,
                                   candles_1h=candles(1100, 3600), candles_1m={},
                                   _allow_lookback_extension=False)
    assert r["funding_interval_s"] == 14400
    assert r["funding_events"] == 1 and r["missing_funding"] == 0
    assert r["avg_funding_pct"] == pytest.approx(.005)


@pytest.mark.parametrize("resolution,limit", [("15", .15), ("60", .15), ("240", .15),
                                               ("D", .30), ("1D", .30), ("W", .45), ("1W", .45)])
def test_timeframe_spike_threshold_keeps_bad_data_checks(resolution, limit):
    validator = MarketDataValidator()
    step = validator.RESOLUTION_SECONDS[resolution]
    bars = candles(30, step, start=int(time.time()) - 30 * step)
    bars["h"] = [100 + limit * 100 - 1] * 30
    check = lambda: validator.validate_candlestick_data("SOLUSD", bars, resolution)
    assert check()["is_valid"]
    bars["h"][:6] = [100 + limit * 100 + 1] * 6
    assert not check()["is_valid"] and check()["spike_count"] == 6
    bars["h"] = [101] * 30
    bars["t"][8] += 1
    assert not check()["is_valid"]
    bars["t"][8] -= 1
    bars["l"][4] = 102
    assert not check()["is_valid"]


def signal(side):
    sign = 1 if side == "buy" else -1
    return dict(symbol="SOLUSD", side=side, entry_price=100., stop_loss_price=100 - sign * .5,
                take_profit_price=100 + sign * 1.1, planned_rr_ratio=2.2, atr_14=.4)


def ticker(price, side):
    return dict(success=True, result=dict(mark_price=price, timestamp=time.time(),
                                         bid=price - (.01 if side == "buy" else 0),
                                         ask=price + (.01 if side == "sell" else 0)))


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_demo_basis_does_not_change_market_signal_or_override_drift(side):
    client = venues()
    quotes = [ticker(100, side), ticker(101.06, side)]
    client.get_ticker = Mock(side_effect=lambda symbol, use_execution_venue: quotes[use_execution_venue])
    original = signal(side)
    plan = demo_execution_plan(client, original, 2.2)
    assert plan["market_signal"]["entry_price"] == original["entry_price"] == 100
    assert plan["entry_price"] == 101.06
    assert plan["planned_rr_ratio"] >= 2.2
    assert plan["atr_14"] == pytest.approx(.40424)
    assert abs(plan["stop_loss_price"] - 101.06) == pytest.approx(.5053, abs=.0001)
    with pytest.raises(ValueError):
        demo_execution_plan(client, plan, 2.2)

    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    admin = bot.format_trade_proposal_card(plan)
    public = bot.format_subscriber_trade_proposal_card(plan)
    assert "TESTNET ORDER" in admin and "$101.06" in admin
    assert "$100.00" in public and "$101.06" not in public

    orch = MultiAgentTradingOrchestrator.__new__(MultiAgentTradingOrchestrator)
    orch.client = client
    client.get_positions = Mock(return_value={"success": True, "result": []})
    client.get_wallet_balances = Mock(return_value={"success": True, "result": [
        dict(asset_symbol="USD", balance=500, available_balance=250)]})
    orch.emergency_controller = Mock()
    orch.emergency_controller.is_halted.return_value = (False, "")
    orch.risk_manager = Mock(min_reward_to_risk=2.2, max_risk_per_trade_pct=.01)
    orch.safety_controller = Mock()
    orch.safety_controller.validate_and_issue_token.return_value = {"passed": True}
    plan.update(contracts=1, contract_value=1, required_margin_usd=5, risk_budget=2,
                estimated_liquidation_price=90 if side == "buy" else 110)
    from tests.candle_fixtures import attach_trend
    attach_trend(orch, plan)
    def pending_snapshot(method, path, **kwargs):
        assert (method, path) == ("GET", "/v2/orders")
        assert kwargs["params"]["states"] == "open,pending"
        return {"success": True, "result": []}
    client._request.side_effect = pending_snapshot
    assert orch._fresh_safety(plan)["passed"]
    assert orch._fresh_safety(plan, approved=True)["passed"]
    quotes[1] = ticker(103, side)
    assert not orch._fresh_safety(plan, approved=True)["passed"]
    quotes[1] = ticker(101.06, side)
    quotes[0] = ticker(101.05 if side == "buy" else 98.95, side)
    assert not orch._fresh_safety(plan, approved=True)["passed"]
    assert orch.safety_controller.validate_and_issue_token.call_count == 2


@pytest.mark.parametrize("fault", ["stale", "missing_time", "crossed", "wide", "dislocated", "production"])
def test_demo_mapping_fails_closed(fault):
    client = venues()
    live = ticker(100, "buy")
    demo = ticker(101.06, "buy")
    if fault == "stale":
        live["result"]["timestamp"] -= 120
    elif fault == "missing_time":
        demo["result"].pop("timestamp")
    elif fault == "crossed":
        demo["result"]["bid"] = 102
    elif fault == "wide":
        demo["result"]["bid"] = 100
    elif fault == "dislocated":
        demo = ticker(110, "buy")
    elif fault == "production":
        client.base_url = client.ENV_URLS["india"]
    client.get_ticker = Mock(side_effect=[live, demo])
    with pytest.raises(ValueError):
        demo_execution_plan(client, signal("buy"), 2.2)

def depth(symbol, bid, ask, buys=10, sells=10):
    return dict(symbol=symbol, last_updated_at=time.time()*1e6,
                buy=[dict(price=bid,size=buys)], sell=[dict(price=ask,size=sells)])


@pytest.mark.parametrize("symbol", ["BTCUSD","ETHUSD"])
@pytest.mark.parametrize("side", ["buy","sell"])
def test_split_books_price_limits_and_keep_production_flow(symbol, side):
    from multiagent_team.venue_pricing import demo_quote
    client = venues(symbol)
    # Production is balanced. Demo is heavily skewed and the ticker lags the book.
    live = depth(symbol,99.99,100)
    demo = depth(symbol,100.99,101,90,1)
    def read(method,path,**kw):
        assert method=="GET" and path=="/v2/l2orderbook/"+symbol
        assert not kw["authenticated"] and kw["params"]=={"depth":10}
        venue = kw["base_url_override"]
        assert venue in (client.base_url,client.market_data_base_url)
        return dict(success=True,result=demo if venue==client.base_url else live)
    client._request.side_effect = read
    client.get_ticker = Mock(return_value=ticker(101.05 if side=="buy" else 100.94,side))
    candidate = dict(signal(side),symbol=symbol,planned_rr_ratio=2)
    plan = demo_execution_plan(client,candidate,2)
    entry = plan["entry_price"]
    assert entry == (101 if side=="buy" else 100.99)
    assert plan["order_flow_profile"]["order_book_imbalance"]["obi_ratio"]==0
    assert abs(plan["take_profit_price"]-entry)+1e-9 >= 2*abs(entry-plan["stop_loss_price"])
    demo["buy"][0]["price"] += .01
    demo["sell"][0]["price"] += .01
    quote = demo_quote(client,symbol,side,plan["market_signal"])
    assert quote["bid_price"]==pytest.approx(101)
    assert quote["ask_price"]==pytest.approx(101.01)
    assert quote["mark_price"]==client.get_ticker.return_value["result"]["mark_price"]
    assert plan["entry_price"]==entry
    client.get_ticker.assert_called_with(symbol,use_execution_venue=True)


@pytest.mark.parametrize("fault",["wrong_symbol","crossed","stale","future","zero_size","nan","empty","unsorted"])
def test_invalid_depth_never_falls_back_to_ticker(fault):
    from multiagent_team.venue_pricing import fresh_quote
    client = venues("ETHUSD")
    client.get_ticker = Mock(return_value=ticker(100,"buy"))
    book = depth("ETHUSD",99.99,100)
    if fault=="wrong_symbol":
        book["symbol"]="BTCUSD"
    elif fault=="crossed":
        book["buy"][0]["price"]=101
    elif fault=="stale":
        book["last_updated_at"]-=11e6
    elif fault=="future":
        book["last_updated_at"]+=10e6
    elif fault=="zero_size":
        book["sell"][0]["size"]=0
    elif fault=="nan":
        book["sell"][0]["price"]=float("nan")
    elif fault=="empty":
        book["buy"]=[]
    else:
        book["buy"].append(dict(price=100.01,size=3))
    client._request.side_effect = None
    client._request.return_value = dict(success=True,result=book)
    with pytest.raises(ValueError):
        fresh_quote(client,"ETHUSD",execution=True)
