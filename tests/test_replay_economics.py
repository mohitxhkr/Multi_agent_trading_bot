"""Deterministic checks for replay units, decision timing and statistical gates."""
from unittest.mock import Mock, patch

import pytest

from multiagent_team.time_machine_agent import (
    PAPER_WINDOWS, TimeMachineAgent, bootstrap_mean_confidence_interval,
    funding_cost, replay_regime,
)
from scripts.audit_trade_selection import START, candles
from src.delta_client import DeltaExchangeClient
from src.trade_policy import ROUND_TRIP_COST, execution_costs, reserved_cost


def candidate(side="buy"):
    sign = 1 if side == "buy" else -1
    return dict(symbol="BTCUSD", side=side, entry_price=100,
                stop_loss_price=100 - sign * 0.4, take_profit_price=100 + sign * 1.2)


def simulate(bars, signals, side="buy", **kwargs):
    machine = TimeMachineAgent()
    with patch.object(machine, "_matches_historical_strategy",
                      side_effect=lambda **data: data["i"] in signals and data["side"] == side):
        return machine.simulate_setup(candidate(side), bars, **kwargs)


@pytest.mark.parametrize("symbol,interval,fee", [
    ("BTCUSD", 28800, .0005), ("ETHUSD", 28800, .0005),
    ("SOLUSD", 28800, .0005), ("PAXGUSD", 14400, .0001),
])
def test_fee_and_spread_units(monkeypatch, symbol, interval, fee):
    monkeypatch.setenv(f"TM_{symbol}_SLIPPAGE_BPS", "2")
    costs = execution_costs(symbol, .02)
    assert costs.interval == interval
    assert costs.round_trip(100, 110) == pytest.approx((1.18 * fee + .0001 + .0002) * 2.1)
    assert costs.risk_rate(100, 99) >= ROUND_TRIP_COST
    assert reserved_cost({"risk_cost_rate": costs.risk_rate(100, 99)}) == costs.risk_rate(100, 99)


def test_product_overrides_and_invalid_metadata():
    product = dict(taker_commission_rate="0.0008", product_specs={"rate_exchange_interval": 3600})
    costs = execution_costs("BTCUSD", product=product)
    assert costs.interval == 3600 and costs.taker == .0008
    with pytest.raises(ValueError):
        execution_costs("BTCUSD", float("nan"))
    with pytest.raises(ValueError):
        execution_costs("BTCUSD", product={"notional_type": "inverse"})


@pytest.mark.parametrize("sign", [1, -1])
def test_funding_snapshot_and_side(sign):
    rates = {14400: .01, 28800: -.02}
    prices = [100] * 33
    prices[16] = 110
    assert funding_cost(rates, 14400, 0, 13500, prices, 0, sign) == (0, 0, 0)
    assert funding_cost(rates, 14400, 14400, 14400, prices, 16, sign) == (0, 0, 0)
    value, count, absent = funding_cost(rates, 14400, 0, 28800, prices, 0, sign)
    assert value == pytest.approx(sign * (.00011 - .0002))
    assert (count, absent) == (2, 0)


def test_funding_requests_are_public_chunked_and_cached():
    client = DeltaExchangeClient.__new__(DeltaExchangeClient)
    client.base_url = "https://example.invalid"
    client.resolve_symbol = Mock(return_value="BTCUSD")

    def fetch(method, path, params, authenticated, **kwargs):
        assert not authenticated and method == "GET" and path == "/v2/history/candles"
        assert params["symbol"] == "FUNDING:BTCUSD" and params["resolution"] == "1h"
        assert params["end"] - params["start"] < 1900 * 3600
        return dict(success=True, result=[dict(time=t, close="0.01")
                    for t in range(params["start"], params["end"] + 1, 3600)])

    client._request = Mock(side_effect=fetch)
    machine = TimeMachineAgent(client)
    end = 2000 * 3600
    assert machine._funding_rates("BTCUSD", 0, end, 28800)[end] == .01
    machine._funding_rates("BTCUSD", 0, end, 28800)
    assert client._request.call_count == 2


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_cost_inclusive_stop_is_one_risk_unit(side):
    bars = candles(100)
    bars["l" if side == "buy" else "h"][31] = 99 if side == "buy" else 101
    report = simulate(bars, {30}, side)
    assert report["expected_value_r"] == -1
    assert report["side"] == side and report["sample_size"] == 1
    assert report["verdict"] == "INSUFFICIENT_SAMPLE" and not report["passed"]


def test_missing_settlement_blocks_and_side_changes_funding_sign():
    bars = candles(100, start=28800 * 20)
    buy = simulate(bars, {30}, funding_rates={})
    assert buy["verdict"] == "INSUFFICIENT_DATA" and buy["missing_funding"] == 1
    for side, expected in (("buy", .01), ("sell", -.01)):
        report = simulate(bars, {30}, side, funding_rates={str(bars["t"][32]): .01})
        assert report["timeouts"] == report["funding_events"] == 1
        assert report["avg_funding_pct"] == pytest.approx(expected)
        assert report["expected_value_r"] < 0


def test_intrabar_order_requires_matching_parent():
    bars = candles(100)
    minutes = candles(15, 60, bars["t"][31])
    bars["h"][31] = minutes["h"][1] = 102
    bars["l"][31] = minutes["l"][2] = 99
    report = simulate(bars, {30}, candles_1m=minutes)
    assert report["minute_bars_used"] == report["wins"] == 1
    minutes["h"][1] = 101.9
    report = simulate(bars, {30}, candles_1m=minutes)
    assert report["minute_bars_used"] == 0 and report["losses"] == 1


def test_regime_only_uses_information_through_signal():
    closes = list(range(100, 115)) + [10] * 20
    assert replay_regime(closes, 14) == "UP"
    assert replay_regime(closes, 15) == "DOWN"
    assert replay_regime(closes, 34) == "RANGE"
    bars = candles(100)
    bars["c"][-1] = bars["h"][-1] = 102
    report = simulate(bars, {30})
    assert report["regime_excluded"] > 0 and report["total_matches"] == 0


def test_recent_decline_rejects_positive_full_history():
    bars = candles(96 * 90)
    signals = range(40, len(bars["t"]) - 24, 20)
    for i in signals:
        if i < 96 * 60:
            bars["h"][i + 1] = 102
        else:
            bars["l"][i + 1] = 99
    report = simulate(bars, signals)
    assert report["expected_value_r"] > .10 and report["recent_expected_value_r"] < 0
    assert not report["passed"] and "Recent 30-day" in report["reason"]


def test_block_bootstrap_reproducible_and_uncertainty_rejects():
    sample = ([-1.] * 4 + [1.3] * 4) * 5
    low, high = bootstrap_mean_confidence_interval(sample, block_size=3)
    assert (low, high) == bootstrap_mean_confidence_interval(sample, block_size=3)
    assert low < 0 < high
    bars = candles(900)
    signals = range(40, 840, 20)
    for i in signals:
        if (i - 40) % 160 < 80:
            bars["l"][i + 1] = 99
        else:
            bars["h"][i + 1] = 102
    report = simulate(bars, signals)
    assert report["expected_value_r"] > .05 and report["bootstrap_ci_net_ev"][0] < 0
    assert "bootstrap_ci_net_ev" in report and len(report["bootstrap_ci_net_ev"]) == 2


@pytest.mark.parametrize("symbol", PAPER_WINDOWS)
def test_paper_windows_have_no_future_bars_or_live_authority(symbol):
    asof = START + 180 * 86400 + 900
    setup = dict(candidate(), ts=asof, symbol=symbol)
    machine = TimeMachineAgent(client=Mock())

    def check(setup, bars, hourly, **kwargs):
        assert bars["t"][-1] == asof - 900 and hourly["t"][-1] == asof - 4500
        assert len(bars["t"]) == 4 * len(hourly["t"])
        assert len(bars["t"]) // 96 in set(PAPER_WINDOWS[symbol]) | {90}
        return {"passed": True}

    with patch.object(machine, "simulate_setup", side_effect=check):
        result = machine.paper_windows(setup, candles(181 * 96), candles(181 * 24, 3600), funding_rates={})
    assert machine.lookback_days == 90 and result["would_pass"] and not result["passed"]
    assert all(r["paper_only"] and not r["passed"] for r in result["reports"].values())
    assert not machine.client.mock_calls
