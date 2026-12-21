"""Closed-bar evidence and regular profile checks. No exchange access."""
from unittest.mock import Mock

import pytest

from multiagent_team.orchestrator import MultiAgentTradingOrchestrator as Bot
from multiagent_team.strategy_agent import (
    REGULAR_FLOORS, confluence_score, regular_profile, structure_points,
)
from tests.candle_fixtures import trend_snapshot


@pytest.fixture(params=[("BTCUSD","buy"), ("BTCUSD","sell"), ("ETHUSD","buy"), ("ETHUSD","sell")])
def case(request):
    symbol, side = request.param
    direction, other = ("BULLISH","BEARISH") if side=="buy" else ("BEARISH","BULLISH")
    bot = Bot.__new__(Bot)
    bot.system_monitor = Mock()
    fp = dict(bias=direction,vol_ratio=1.2)
    raw = dict(symbol=symbol, status="CONFIRMED", trend_snapshot=trend_snapshot(direction),
               directional_bias=direction, macro_4h=dict(regime="MACRO_"+direction),
               macro_15m=dict(macd=dict(bias=direction),candlestick_footprints=fp),
               _raw_candles_15m=dict(o=[100],h=[102],l=[98],c=[101 if side=="buy" else 99]))
    def gate(profile,points):
        trade = dict(symbol=symbol,side=side,regular_profile=profile,regular_floor=REGULAR_FLOORS[profile],
                     candlestick_footprints_profile=fp,score=confluence_score(points),
                     confluence_breakdown=dict(raw_score=points),trend_snapshot=raw["trend_snapshot"])
        return bot._apply_trend_orderflow_gate([trade],dict(symbols_data={symbol:raw}))
    return bot,raw,gate,side,direction,other


def test_structure_credit(case):
    _,_,_,side,direction,other = case
    for label in ("NORMAL","INSUFFICIENT_DATA"):
        assert structure_points(dict(structure_type=label),side)==0
    aligned = dict(structure_type="ALIGNED_STRUCTURE",trend=direction)
    assert structure_points(aligned,side)==10
    assert structure_points(dict(aligned,trend=other),side)==0
    assert structure_points(dict(aligned,trend="NEUTRAL"),side)==0
    assert structure_points(dict(structure_type=direction+"_BOS",bos_detected=True),side)==24
    assert structure_points(dict(structure_type=direction+"_CHOCH",choch_detected=True),side)==25


def test_continuation_and_momentum(case):
    _,raw,gate,side,direction,other = case
    raw["directional_bias"]="NEUTRAL"
    assert gate("continuation",80)
    assert not gate("breakout",95)
    raw["directional_bias"]=direction
    assert not gate("breakout",92)
    assert gate("breakout",93)
    assert not gate("impulse",100)
    raw["macro_15m"]["candlestick_footprints"]["vol_ratio"]=1.5
    assert not gate("impulse",94)
    assert gate("impulse",95)
    raw["macro_15m"]["macd"]["bias"]=other
    assert not gate("continuation",100)


def test_retest_and_pullback(case):
    bot,raw,gate,side,direction,other = case
    raw["macro_15m"]["macd"]["bias"]="NEUTRAL"
    assert gate("pullback",80)
    assert not gate("retest",87)
    retest = direction+"_FVG_RETEST"
    assert regular_profile("FVG",side,{},retest,False,False)=="retest"
    raw["macro_15m"]["fvg"]=dict(retest_type=retest,retest_active=True)
    assert gate("retest",80)
    raw["macro_15m"]["fvg"]["retest_type"]=other+"_FVG_RETEST"
    assert not all(bot._profile_alignment(side,raw,"retest"))
    raw["macro_15m"]["candlestick_footprints"]["bias"]=other
    assert not gate("pullback",95)


def test_reversal_rechecks_after_confirmation(case):
    bot,raw,gate,side,direction,other = case
    raw["directional_bias"]=other
    raw["trend_snapshot"]["1h"]=other
    assert regular_profile("Sweep",side,{},"NONE",False,True)=="reversal"
    assert not gate("sweep",100)
    raw["liquidity"]=dict(sweep_type="BULLISH_SSL_SWEEP" if side=="buy" else "BEARISH_BSL_SWEEP",
                          mss_confirmed=True)
    assert not gate("sweep",81)
    trade, = gate("sweep",82)
    assert not bot._regular_warning(trade,raw["trend_snapshot"])
    assert bot._regular_warning(dict(trade,is_scale_in=True),raw["trend_snapshot"])
    raw["trend_snapshot"]["4h"]=other
    assert not gate("sweep",100)
    raw["trend_snapshot"]["4h"]=direction
    raw["liquidity"]["mss_confirmed"]=False
    bot.regime_analyst=Mock()
    bot.regime_analyst.analyze_symbol.return_value=raw
    bot.safety_controller=Mock()
    result=bot._fresh_safety(trade,approved=True)
    assert not result["passed"] and "Sweep" in result["reason"]
    bot.safety_controller.validate_and_issue_token.assert_not_called()
