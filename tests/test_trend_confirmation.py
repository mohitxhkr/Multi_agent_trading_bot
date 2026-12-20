from unittest.mock import Mock

import pytest

from multiagent_team.orchestrator import MultiAgentTradingOrchestrator as Bot
from src.trade_policy import trend_warning
from tests.candle_fixtures import trend_snapshot


@pytest.mark.parametrize("frame", ["15m", "1h", "4h"])
@pytest.mark.parametrize("value", [None, "UNKNOWN", ""])
def test_missing_direction_is_never_neutral(frame, value):
    trend = trend_snapshot(now=14400)
    trend[frame] = value
    for scalp in (True, False):
        assert trend_warning(trend, "sell", 14400, scalp=scalp, sideways=True)


def test_missing_4h_close_and_future_or_stale_bars():
    for close in (None, 0, 28800):
        trend = trend_snapshot(now=14400)
        trend["closes"][14400] = close
        assert trend_warning(trend, "buy", 14400)


def test_scalp_continuation_range_and_add_are_distinct():
    trend = trend_snapshot(now=14400)
    assert not trend_warning(trend, "sell", 14400, scalp=True, sideways=True)
    assert trend_warning(trend, "sell", 14400, scalp=True)
    trend["1h"] = "BULLISH"
    assert not trend_warning(trend, "sell", 14400, scalp=True, sideways=True)
    assert trend_warning(trend, "sell", 14400, scalp=True, sideways=True, adding=True)
    trend["4h"] = trend["15m"] = "BEARISH"
    assert not trend_warning(trend, "sell", 14400, scalp=True)
    trend["4h"] = "BULLISH"
    for sideways in (True, False):
        assert trend_warning(trend, "sell", 14400, scalp=True, sideways=sideways)


@pytest.mark.parametrize("symbol", ["BTCUSD", "ETHUSD"])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("fault", ["1h", "4h", "macd", "bias", "missing", "feed"])
def test_regular_confirmation_rechecks_before_token(symbol, side, fault):
    orch = Bot.__new__(Bot)
    orch.regime_analyst = Mock()
    orch.safety_controller = Mock()
    aligned, opposite = ("BULLISH", "BEARISH") if side == "buy" else ("BEARISH", "BULLISH")
    trade = dict(symbol=symbol, side=side, trend_snapshot=trend_snapshot(aligned), regular_trend_gate=True)
    latest = dict(symbol=symbol, status="CONFIRMED", trend_snapshot=trend_snapshot(aligned),
                  directional_bias=aligned, macro_15m={"macd": {"bias": aligned}})
    if fault == "feed":
        orch.regime_analyst.analyze_symbol.side_effect = TimeoutError("exchange unavailable")
    elif fault == "missing":
        latest.pop("trend_snapshot")
    elif fault == "bias":
        latest["directional_bias"] = opposite
        latest["regime"] = "TRENDING_UP" if side == "buy" else "TRENDING_DOWN"
    elif fault == "macd":
        latest["macro_15m"]["macd"]["bias"] = opposite
    else:
        latest["trend_snapshot"][fault] = opposite
    orch.regime_analyst.analyze_symbol.return_value = latest
    result = orch._fresh_safety(trade, approved=True)
    assert not result["passed"]
    if fault != "feed":
        assert "CONFLICT" in result["reason"] or "TREND_DATA" in result["reason"] or "MACD" in result["reason"]
    orch.regime_analyst.analyze_symbol.assert_called_once_with(symbol, resolution="15")
    orch.safety_controller.validate_and_issue_token.assert_not_called()


def test_regular_gate_keeps_observed_neutral_and_rejects_unknown():
    orch = Bot.__new__(Bot)
    orch.system_monitor = Mock()
    for symbol in ("BTCUSD", "ETHUSD"):
        candidate = dict(symbol=symbol, side="sell", score=96,
                         candlestick_footprints_profile=dict(bias="BEARISH", vol_ratio=2))
        raw = dict(directional_bias="BEARISH", macro_15m={"macd": {"bias": "BEARISH"}})
        for reading in (None, "UNKNOWN", "MACRO_NEUTRAL"):
            raw["macro_4h"] = {"regime": reading}
            accepted = orch._apply_trend_orderflow_gate([candidate], {"symbols_data": {symbol: raw}})
            assert bool(accepted) == (reading == "MACRO_NEUTRAL")
