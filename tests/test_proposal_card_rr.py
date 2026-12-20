from unittest.mock import Mock

import pytest

from multiagent_team.strategy_agent import StrategyAgent
from paper_scalp.demo import plan
from src.telegram_bot import TelegramConfirmationBot


@pytest.mark.parametrize("symbol,entry,atr", [("BTCUSD", 70000, 400), ("ETHUSD", 2000, 20)])
@pytest.mark.parametrize("side,sign", [("buy", 1), ("sell", -1)])
def test_regular_uses_two_r_target_and_cards_show_actual_ratio(symbol, entry, atr, side, sign):
    learner = Mock()
    learner.get_pattern_adjustment.return_value = {"can_trade": True, "score_adjustment": 0}
    agent = StrategyAgent(target_rr_ratio=2, adaptive_learner=learner, demo_costs=True)
    analysis = dict(symbol=symbol, current_price=entry, spread_pct=.02, atr_14=atr,
                    liquidity=dict(sweep_type="BULLISH_SSL_SWEEP" if sign == 1 else "BEARISH_BSL_SWEEP",
                                   mss_confirmed=True, liquidity_structure="SWEEP_MSS_CONFIRMED"),
                    high_probability_setup=dict(qualified=True, side=side, score=85,
                                                entry_price=entry, stop_loss_price=entry-sign*atr,
                                                take_profit_price=entry+sign*atr*3, atr_14=atr))
    trade = agent.evaluate_setup(analysis)
    assert trade is not None
    risk = abs(trade["entry_price"] - trade["stop_loss_price"])
    assert abs(trade["take_profit_price"] - trade["entry_price"]) == pytest.approx(2*risk)
    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    for card in (bot.format_trade_proposal_card(trade), bot.format_subscriber_trade_proposal_card(trade)):
        assert "<b>Risk to Reward Ratio:</b> <b>1 : 2.00</b>" in card
        assert "<b>PROFILE:</b> Regular" in card and "<b>" in card
    assert "[NEW TRADE PROPOSAL]" in bot.format_trade_proposal_card(trade)
    assert "[TRADE SIGNAL PROPOSAL]" in bot.format_subscriber_trade_proposal_card(trade)


@pytest.mark.parametrize("symbol,entry,tick", [("BTCUSD", 70000, .5), ("ETHUSD", 2000, .05)])
def test_scalp_plan_and_cards_show_two_r(symbol, entry, tick):
    client = Mock(environment="testnet_india", base_url="https://cdn-ind.testnet.deltaex.org")
    client.get_product_info.return_value = dict(symbol=symbol, tick_size=tick, lot_size=1,
                                               contract_value=.001 if symbol == "BTCUSD" else .01)
    client.round_to_tick.side_effect = lambda _, price: round(round(price/tick)*tick, 4)
    trade = plan(Mock(client=client), symbol,
                 dict(kind="regime_short", atr=entry*.002, sideways=False, signal=123), entry)
    trade.update(scalp_history={}, approve_by="12:00 IST", cancel_at="12:01 IST")
    assert (trade["entry_price"]-trade["take_profit_price"])/(trade["stop_loss_price"]-trade["entry_price"]) == pytest.approx(2)
    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    for card in (bot.format_trade_proposal_card(trade), bot.format_subscriber_trade_proposal_card(trade)):
        assert "<b>Risk to Reward Ratio:</b> <b>1 : 2.00</b>" in card
        assert "<b>PROFILE:</b> 29-minute scalp" in card and "Automatic trailing" in card
