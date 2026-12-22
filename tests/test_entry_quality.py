import json
import time
from unittest.mock import Mock

import pytest

from multiagent_team import exposure_coach
from multiagent_team.adaptive_learning import AdaptiveLearningEngine
from multiagent_team.orchestrator import MultiAgentTradingOrchestrator as Bot
from paper_scalp.history import assess
from src.entry_quality import price_action, quality, net_reward
from src.telegram_bot import TelegramConfirmationBot
from src.trailing_stop_manager import TrailingStopManager


def bars():
    end = int(time.time())//300*300
    return dict(t=list(range(end-3900, end, 300)), o=[100]*13, h=[101]*13,
                l=[99]*13, c=[100]*13, v=[10]*13)


def proposal(symbol):
    return dict(symbol=symbol, strategy_name="Breakdown", side="sell", score=95,
                entry_price=100, stop_loss_price=101, take_profit_price=98)


@pytest.mark.parametrize("symbol", ["BTCUSD","ETHUSD"])
@pytest.mark.parametrize("side", ["buy","sell"])
def test_break_rejection_requires_failure_to_hold(symbol,side):
    d = bars()
    if side == "buy":
        d["h"][-1],d["c"][-1] = 102,99.5
    else:
        d["l"][-1],d["c"][-1] = 98,100.5
    assert price_action(d,side,"Breakout",symbol) == "FAILED_BREAKOUT"
    d["c"][-1] = 101.9 if side=="buy" else 98.1
    assert price_action(d,side,"Breakout",symbol) is None
    d["t"][-1] -= 300
    assert price_action(d,side,"Breakout",symbol) == "STALE_CONFIRMATION"
    assert price_action(None,side,"Breakout",symbol) == "MISSING_CONFIRMATION"


@pytest.mark.parametrize("scalp", [False,True])
def test_momentum_exhaustion_by_asset_and_range_exception(scalp):
    d = bars()
    d["l"][-1], d["c"][-1], d["v"][-1] = 98,100,17
    assert price_action(d,"sell","Impulse","BTCUSD",scalp=scalp) == "MOMENTUM_EXHAUSTED"
    assert price_action(d,"sell","Impulse","ETHUSD",scalp=scalp) is None
    assert price_action(d,"sell","SC29 range","BTCUSD",scalp=True,sideways=True) is None
    d["l"][-1],d["c"][-1],d["v"][-1] = 97,99.5,22
    assert price_action(d,"sell","Impulse","ETHUSD",scalp=scalp) == "MOMENTUM_EXHAUSTED"


def test_sc29_weakening_despite_bearish_close():
    d = bars()
    d["l"][-2],d["c"][-2] = 96,96
    d["o"][-1],d["h"][-1],d["l"][-1],d["c"][-1],d["v"][-1] = 98,98.5,93.5,95,30
    assert price_action(d,"sell","SC29 trend","ETHUSD",scalp=True) == "MOMENTUM_EXHAUSTED"
    d["c"][-1] = 93.6
    assert not price_action(d,"sell","SC29 trend","ETHUSD",scalp=True)


@pytest.mark.parametrize("symbol", ["BTCUSD","ETHUSD"])
@pytest.mark.parametrize("scalp", [True, False])
def test_net_quality_and_learned_rank_do_not_resize(symbol,scalp):
    t = proposal(symbol)
    if scalp:
        t.update(strategy_name="SC29 trend",close_location=.18)
    before = t.copy()
    now = time.time()
    row = dict(symbol=symbol,side="SELL",strategy=t["strategy_name"],exit_timestamp=now-5,net_r=-1)
    cohort = [dict(row,trade_id=i) for i in range(1,6)]
    neutral = quality(t,{},scalp=scalp)
    assert 0 < neutral["net_rr"] < 2
    assert quality(t,{},cohort,scalp=scalp)["rank"] < neutral["rank"]
    other = "ETHUSD" if symbol=="BTCUSD" else "BTCUSD"
    wrong = [dict(row,trade_id=9,**kw) for kw in [dict(side="buy"),dict(symbol=other),
             dict(strategy="another"),dict(exit_timestamp=now+600),dict(net_r=float("nan"))]]
    assert quality(t,{},cohort[:4]+wrong+cohort[:4],scalp=scalp)["rank"] == neutral["rank"]
    assert net_reward(t,scalp=scalp,spread=.2) < neutral["net_rr"]
    assert net_reward(dict(t,take_profit_price=99.99),scalp=scalp) < 0
    assert before == t


def test_weak_samples_do_not_inflate_rank_or_erase_loss_streak():
    positive = dict(net_r=1,normal_r=1)
    assert assess([])["shrunk_ev_r"] is None
    assert assess([positive]*3)["shrunk_ev_r"] == 0
    assert assess([positive]*12)["shrunk_ev_r"] == .5
    assert not assess([dict(net_r=-1,normal_r=-1)]*5)["passed"]


def test_volatility_belongs_to_asset_not_portfolio(tmp_path,monkeypatch):
    path = tmp_path/"posture.json"
    monkeypatch.setattr(exposure_coach,"POSTURE_STATE_FILE",str(path))
    posture = dict(posture="BEARISH_TREND_EXPANSION",observed_at=time.time(),
                   volatility_by_symbol={"BTCUSD":"HIGH_VOLATILITY","ETHUSD":"NORMAL"})
    path.write_text(json.dumps(posture))
    manager = TrailingStopManager.__new__(TrailingStopManager)
    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    for sym in ("BTCUSD","ETHUSD"):
        trade = dict(proposal(sym),exposure_posture=posture)
        assert manager._is_market_highly_volatile(trade) == (sym=="BTCUSD")
        Bot._attach_zones(trade,dict(volatility_state=posture["volatility_by_symbol"][sym],
                                      _raw_candles_5m=bars()))
        assert ("· volatile" in bot.format_trade_proposal_card(trade)) == (sym=="BTCUSD")
    initially_high = dict(proposal("ETHUSD"), is_high_volatility=True)
    assert not manager._is_market_highly_volatile(initially_high)
    path.write_text(json.dumps(dict(posture,observed_at=time.time()-1000)))
    assert manager._is_market_highly_volatile(initially_high)
    assert not manager._is_market_highly_volatile(proposal("BTCUSD"))


def test_range_and_trend_learning_do_not_share_breakout_key():
    engine = AdaptiveLearningEngine.__new__(AdaptiveLearningEngine)
    assert len({engine._derive_pattern_key("ETHUSD","sell",s,{})
                for s in ("SSL_SWEEP","BSL_SWEEP","EMA_PULLBACK","Breakout")}) == 4


def test_failed_break_cannot_reach_sizing():
    bot = Bot.__new__(Bot)
    bot.risk_gatekeeper = Mock()
    trade = proposal("BTCUSD")
    d = bars()
    d["l"][-1],d["c"][-1] = 98,100.5
    bot._attach_zones(trade, dict(_raw_candles_5m=d))
    assert bot._evaluate_risk(trade, {})["reason"] == "FAILED_BREAKOUT"
    bot.risk_gatekeeper.evaluate_candidate.assert_not_called()


def test_closed_scalp_learns_only_verified_fills_once(tmp_path):
    from types import SimpleNamespace
    from paper_scalp.demo import learn_closed_scalp
    learner = AdaptiveLearningEngine(*(str(tmp_path/name) for name in ("memory","config","trades")))
    learner._update_learning_from_trade = Mock()
    now = time.time()
    intent = dict(cid="sc29ETHUSD1234567890", strategy="SC29 trend", entry_order_ids=["1"],
                  side="sell", opened_contracts=1, last_seen=now, contract_value=.01,
                  initial_sl=2020, initial_tp=1960, rank=70)
    o = SimpleNamespace(client=Mock(),adaptive_learner=learner,_scalp_intents={"ETHUSD":intent})
    fill = dict(product_symbol="ETHUSD",size=1,commission=.01,price=2000)
    rows = [dict(fill,id=101,order_id=1,side="sell",created_at=now-120)]
    o.client.get_fills.return_value = dict(success=True,result=rows)
    learn_closed_scalp(o,"ETHUSD")
    assert not learner.verified_trades
    rows.append(dict(fill,id=102,order_id=2,side="buy",created_at=now-60))
    o.client.get_funding_cost.return_value = None
    learn_closed_scalp(o,"ETHUSD")
    assert not learner.verified_trades
    o.client.get_funding_cost.return_value = .01
    learn_closed_scalp(o,"ETHUSD")
    learn_closed_scalp(o,"ETHUSD")
    assert len(learner.verified_trades) == 1
    assert learner.verified_trades[0]["net_pnl_usd"] == -.03
    assert learner.verified_trades[0]["net_r"] == -.15
    learner._update_learning_from_trade.assert_not_called()


def test_zero_gross_does_not_double_charge_costs(tmp_path):
    learner = AdaptiveLearningEngine(*(str(tmp_path/name) for name in ("memory","config","trades")))
    ok,_,row = learner.ingest_trade_record(
        dict(symbol="BTCUSD",trade_id="flat",side="sell",entry_price=100,exit_price=100,
             initial_sl=101,contracts=1,realized_pnl=-.02,gross_pnl=0,fees=.02),update_patterns=False)
    assert ok and row["net_pnl_usd"] == -.02


def test_card_displays_rank_and_cost_estimate_without_changing_confluence():
    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    trade = proposal("BTCUSD")
    trade["entry_quality"] = quality(trade,{})
    card = bot.format_trade_proposal_card(trade)
    assert "⭐ Rank" in card and "Est. net R:R" in card and trade["score"] == 95
    assert "Est. net" not in bot.format_subscriber_trade_proposal_card(trade)


@pytest.mark.parametrize("symbol,other", [("BTCUSD","ETHUSD"),("ETHUSD","BTCUSD")])
def test_pending_entry_reserves_exposure_but_protection_does_not(symbol,other):
    from paper_scalp.demo import regular_reservations, Blocked
    bot = Mock()
    bot.client.environment = "testnet_india"
    bot.client.base_url = "https://cdn-ind.testnet.deltaex.org"
    bot.risk_manager.max_dollar_risk_per_trade = 5
    rows = [dict(symbol=symbol, reduce_only=True),
            dict(symbol=symbol, bracket_order=True, stop_order_type="stop_loss_order"),
            dict(product_symbol=other, size=1, side="sell", limit_price=3000)]
    bot.client._request.return_value = dict(success=True, result=rows)
    pending, = regular_reservations(bot, symbol)
    assert pending["size"] == -1 and pending["margin"] > 0 and pending["dollar_risk"] == 5
    with pytest.raises(Blocked,match="already pending"):
        regular_reservations(bot,other)
    bot.client._request.return_value = dict(success=False)
    with pytest.raises(Blocked):
        regular_reservations(bot,symbol)


def test_confirmation_shares_scalp_lock_and_respects_veto():
    from paper_scalp.alerts import ENTRY
    bot = Bot.__new__(Bot)
    bot.execution_agent = Mock()
    def verify(trade, approved):
        assert ENTRY.locked() and approved
        return {"passed":False}
    bot._fresh_safety = verify
    assert bot._submit_confirmed(proposal("BTCUSD")) == ({"passed":False},None)
    bot.execution_agent.execute_approved_trade.assert_not_called()
    assert not ENTRY.locked()


def test_approval_deadlines_fail_closed():
    from src.trade_policy import approval_expired
    for deadline in (None, "bad", float("nan"), float("inf"), 99, 100):
        assert approval_expired(dict(approval_expiry=deadline),100)
    assert approval_expired(dict(approval_expiry=102),100,dict(expires_at=100))
    assert not approval_expired(dict(approval_expiry=102),100,dict(expires_at=101))


@pytest.mark.parametrize("rate", [float("nan"), float("inf"), -0.1])
def test_invalid_cost_reserve_is_not_silently_ignored(rate):
    with pytest.raises(ValueError, match="Invalid cost reserve"):
        net_reward(dict(proposal("ETHUSD"), risk_cost_rate=rate))
