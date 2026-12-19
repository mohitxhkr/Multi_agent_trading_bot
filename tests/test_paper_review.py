from copy import deepcopy
from unittest.mock import Mock

import pytest

from multiagent_team.paper_review import observe, outcomes, paper_score
from multiagent_team.time_machine_agent import ReplayBracket, TimeMachineAgent, funding_cost
from src.monitoring import SystemMonitor
from src.trade_policy import execution_costs


def setup(symbol="BTCUSD", ev=-0.1, win_rate=25):
    return dict(signal_timestamp=900, symbol=symbol, side="buy", entry_price=100,
                stop_loss_price=99, take_profit_price=102, is_high_volatility=False,
                time_machine=dict(passed=False, verdict="REJECTED", sample_size=50,
                                  expected_value_r=ev, win_rate_pct=win_rate, spread_bps=1,
                                  slippage_bps=2, funding_interval_s=28800, taker_rate=0.0005))


def bars(ts=960, n=360):
    return dict(t=list(range(ts, ts + n * 60, 60)), o=[100.] * n, h=[100.] * n,
                l=[100.] * n, c=[100.] * n)


def test_target_first_can_lose_with_managed_exit():
    # Bar 0 closes at +1.5R so the volatile stage-1 trail (lock -0.15 at r>=1.2)
    # lifts the stop to 99.85; bar 1's dip hits the trailed stop while the raw
    # barrier sequence only reaches the target on bar 2 -> managed loss.
    path = bars(900, 3)
    path.update(o=[100.0, 101.5, 100.5], h=[101.5, 101.8, 102.0],
                l=[100.0, 99.7, 100.5], c=[101.5, 101.0, 102.0])
    row = setup()
    row["is_high_volatility"] = True
    fixed, net = outcomes(row, path, {}, execution_costs("BTCUSD"), horizon=3)
    assert fixed == "target_first" and net < 0
    assert outcomes(row, path, {}, execution_costs("BTCUSD")) == ("incomplete", None)


def test_gap_and_ambiguous_bar_conservative_in_both_directions():
    for sign in (1, -1):
        trade = ReplayBracket(100, 100 - sign, 100 + 2 * sign, False, .002)
        assert trade.step(100, 103, 97, 100) == 100 - sign
        assert trade.ambiguous
        assert trade.step(100 - 3 * sign, 103, 97, 100) == 100 - 3 * sign


def test_paper_cost_and_minute_settlement():
    c = execution_costs("BTCUSD")
    assert paper_score(setup(), 40, c) > paper_score(setup(), 40, execution_costs("BTCUSD", .2))
    cost, events, missing = funding_cost({3600: 1}, 3600, 3480, 3600, [100, 110, 120], 0, 1,
                                         step_seconds=60)
    assert cost == pytest.approx(.012)
    assert events == 1 and missing == 0


def test_no_lookahead_duplicate_or_live_mutation():
    candidates = [setup(), setup("ETHUSD", -.2, 50)]
    original = deepcopy(candidates)
    machine = TimeMachineAgent()
    state = {}
    assert observe(state, candidates, machine, 923)["pending"] == 2
    assert observe(state, candidates, machine, 1000)["pending"] == 2
    group = state["pending"][0]
    assert group["picks"][group["ev"]]["signal_timestamp"] == 960
    assert group["picks"][group["rank"]]["symbol"] == "ETHUSD"
    for symbol, field, price in (("BTCUSD", "l", 99), ("ETHUSD", "h", 102)):
        path = bars()
        path[field][0] = price
        machine._history_cache[symbol + ":1:2"] = (22560, path)
    assert observe(state, [], machine, 22559)["completed"] == 0
    result = observe(state, [], machine, 22560)
    assert result["ev_losses"] == result["changed"] == result["completed"] == 1
    assert result["rank_losses"] == result["pending"] == 0
    assert observe(state, [], machine, 23000) == result
    assert candidates == original


def test_approved_trades_and_absent_data_are_never_counted_as_paper_wins():
    candidates = [setup(), setup("ETHUSD", -.2, 50)]
    machine = TimeMachineAgent()
    state = {}
    candidates[0]["time_machine"]["passed"] = True
    assert observe({}, candidates, machine, 905)["pending"] == 1
    candidates[0]["time_machine"]["passed"] = False
    assert observe(state, candidates, machine, 910)["pending"] == 2
    result = observe(state, [], machine, 960 + 48 * 3600)
    assert result["missing"] == 1 and result["completed"] == 0


def test_paper_state_persists_without_publishing_price_levels(tmp_path, monkeypatch):
    monitor = SystemMonitor(str(tmp_path / "metrics.json"))
    monkeypatch.setattr("src.monitoring.time.time", lambda: 915)
    monitor.review_rejected([setup(), setup("ETHUSD", -.2, 50)], Mock())
    monitor.record_history_screen({"passed": False, "failed_checks": ["net_ev", "confidence"]})
    monitor.finish_cycle({"code": "TIME_MACHINE_VETO"})
    reloaded = SystemMonitor(monitor.metrics_file)
    assert len(reloaded._paper["pending"]) == 1
    assert "stop_loss_price" not in str(reloaded.daily_report())
    assert "Net EV 1" in reloaded.scan_summary()


def test_single_reject_and_partial_group_are_only_counted_once():
    state = {}
    machine = TimeMachineAgent()
    observe(state, [setup()], machine, 915)
    # Different selections require both symbols to settle before we compare.
    next_candidate = setup("ETHUSD", -.2, 50)
    next_candidate["signal_timestamp"] = 1800
    another = setup()
    another["signal_timestamp"] = 1800
    observe(state, [another, next_candidate], machine, 1815)
    path = bars(n=375)
    path["h"][0] = path["h"][15] = 102
    machine._history_cache["BTCUSD:1:2"] = (25000, path)
    partial = observe(state, [], machine, 25000)
    assert partial["reviewed"] == partial["positive"] == partial["target_first"] == 2
    assert partial["pending"] == 1 and partial["completed"] == 0
    assert observe(state, [], machine, 26000) == partial
    machine._history_cache["ETHUSD:1:2"] = (27000, path)
    final = observe(state, [], machine, 27000)
    assert final["completed"] == 1 and final["positive"] == 3 and final["pending"] == 0
