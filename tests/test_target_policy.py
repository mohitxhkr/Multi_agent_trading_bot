from unittest.mock import Mock, mock_open, patch

import pytest

from multiagent_team.orchestrator import MultiAgentTradingOrchestrator
from multiagent_team.time_machine_agent import ReplayBracket
from multiagent_team.venue_pricing import align_bracket
from src.technical_analysis import calculate_breakout_breakdown_levels
from src.trade_policy import target_at_rr, trailing_levels


@pytest.mark.parametrize("side,stop,target", [("buy", 98, 104), ("sell", 102, 96)])
def test_target_uses_actual_entry_and_stop(side, stop, target):
    assert target_at_rr(100, stop, side) == target
    with pytest.raises(ValueError):
        target_at_rr(100, stop, "sell" if side == "buy" else "buy")
    with pytest.raises(ValueError):
        target_at_rr(100, float("nan"), side)


@pytest.mark.parametrize("side,stop,target,rounded_stop,rounded_target", [
    ("buy", 99.85, 100.30, 99.9, 100.2),
    ("sell", 100.15, 99.70, 100.1, 99.8),
])
def test_tick_rounding_does_not_extend_two_r_target(side, stop, target, rounded_stop, rounded_target):
    plan = dict(side=side, entry_price=100, stop_loss_price=stop, take_profit_price=target, planned_rr_ratio=2)
    align_bracket(plan, {"tick_size": ".1"}, 2)
    assert plan["stop_loss_price"] == rounded_stop
    assert plan["take_profit_price"] == rounded_target
    assert plan["planned_rr_ratio"] == 2


@pytest.mark.parametrize("side,stop,target", [("buy", 98, 104), ("sell", 102, 96)])
def test_radar_recalculates_legacy_plan_for_proposed_entry(side, stop, target):
    bot = MultiAgentTradingOrchestrator.__new__(MultiAgentTradingOrchestrator)
    bot.telegram = Mock(enabled=True)
    bot.telegram.broadcast_message.return_value = 1
    bot.telegram_bot = Mock(is_configured=True)
    bot.regime_analyst = Mock()
    bot.regime_analyst.analyze_symbol.side_effect = RuntimeError("no chart")
    bot._is_counter_trend_direction = Mock(return_value=False)
    bot._check_exposure_posture_gate = Mock(return_value=None)
    bot._attach_zones = Mock()
    bot._screen_history = Mock(return_value={"passed": True})
    bot._evaluate_risk = Mock(return_value={"gate_decision": "REJECTED"})
    status = "TESTING_BREAKOUT" if side == "buy" else "TESTING_BREAKDOWN"
    plan = dict(stop_loss_price=stop, take_profit_price=100 + (1 if side == "buy" else -1)*4.6,
                planned_rr=2.3)
    levels = dict(is_imminent=True, proximity_status=status, breakout_level=100, breakdown_level=100,
                  distance_to_breakout_pct=.2, distance_to_breakdown_pct=.2,
                  bullish_breakout_plan=plan, bearish_breakdown_plan=plan)
    # The chart and state file are incidental to this proposal calculation.
    import src.candlestick_chart  # noqa: F401
    with patch("multiagent_team.orchestrator.os.path.exists", return_value=False), \
            patch("multiagent_team.orchestrator.os.makedirs"), patch("builtins.open", mock_open()):
        assert bot.check_and_dispatch_level_breakout_alerts({"BTCUSD": dict(mark_price=100, key_levels_analysis=levels)}) == 1
    candidate = bot._screen_history.call_args.args[0]
    assert candidate["take_profit_price"] == target
    assert candidate["planned_rr_ratio"] == 2


def test_level_plans_use_two_r():
    levels = calculate_breakout_breakdown_levels(dict(symbol="ETHUSD", current_price=2500, atr_14=20))
    for key in ("bullish_breakout_plan", "bearish_breakdown_plan"):
        plan = levels[key]
        risk = abs(plan["trigger_price"] - plan["stop_loss_price"])
        assert abs(plan["take_profit_price"] - plan["trigger_price"]) == pytest.approx(2*risk, abs=.02)
        assert plan["planned_rr"] == 2


@pytest.mark.parametrize("volatile", [False, True])
@pytest.mark.parametrize("current_r,stage", [(2.8, 2), (3.8, 3), (4.8, 4), (6, 5)])
def test_stop_policy_is_independent_of_target_edits(volatile, current_r, stage):
    next_stage, lock, target = trailing_levels(current_r, stage, 100, 1, volatile)
    assert next_stage >= stage and lock is not None and target is None


@pytest.mark.parametrize("sign", [1, -1])
def test_replay_keeps_original_target_after_trailing(sign):
    bracket = ReplayBracket(100, 100-sign, 100+10*sign, False, .002)
    high, low = sorted((100+4.8*sign, 100+4.9*sign), reverse=True)
    assert bracket.step(100+4.8*sign, high, low, 100+4.8*sign) is None
    assert bracket.target == 100+10*sign


@pytest.mark.parametrize('sign',[1,-1])
@pytest.mark.parametrize('volatile',[False,True])
def test_progressive_replay(sign,volatile):
    bracket = ReplayBracket(100,100-sign,100+2*sign,volatile,.0016)
    def step(r):
        p=100+sign*r
        return bracket.step(p,p,p,p)
    assert step(1.65) is None
    for rung in range(2,7):
        assert step(rung-.15) is None
        assert bracket.target == 100+sign*(rung+1)
        assert step(rung) is None
        assert bracket.stop == 100+sign*(rung-1)
    assert step(5) == 100+5*sign


def test_no_extension_without_confirmed_profit_stop():
    from src.trade_policy import next_target
    assert next_target(100,1,1,101.85,99,102) is None
    assert next_target(100,1,1,102,100.6,102) is None
    assert next_target(100,1,1,101.79,100.6,102) is None
    assert next_target(100,1,1,101.8,100.6,102) == 103
