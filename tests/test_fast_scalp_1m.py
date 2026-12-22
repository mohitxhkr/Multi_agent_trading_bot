from multiagent_team.regime_analyst import analyze_1m_fast_scalp
from src.telegram_bot import TelegramConfirmationBot


def _make_1m_candles(direction="up", n=45, last_vol=200.0):
    base = 75000.0
    o, h, l, c, v = [], [], [], [], []
    step = 10.0 if direction == "up" else (-10.0 if direction == "down" else 0.0)
    for i in range(n):
        op = base + i * step
        cl = op + (step if step != 0 else (2.0 if i % 2 == 0 else -2.0))
        hi = max(op, cl) + 5.0
        lo = min(op, cl) - 5.0
        o.append(op)
        h.append(hi)
        l.append(lo)
        c.append(cl)
        v.append(100.0)
    v[-1] = last_vol
    return {"o": o, "h": h, "l": l, "c": c, "v": v}


def test_1m_bullish_fast_scalp():
    res = analyze_1m_fast_scalp(_make_1m_candles("up", last_vol=180.0))
    assert res["available"] is True
    assert res["bias"] == "BULLISH"
    assert res["fast_scalp_signal"] == "BULLISH_1M_SCALP"
    assert res["volume_ratio"] == 1.8


def test_1m_bearish_fast_scalp():
    res = analyze_1m_fast_scalp(_make_1m_candles("down", last_vol=160.0))
    assert res["available"] is True
    assert res["bias"] == "BEARISH"
    assert res["fast_scalp_signal"] == "BEARISH_1M_SCALP"
    assert res["volume_ratio"] == 1.6


def test_1m_low_volume_returns_no_fast_signal():
    res = analyze_1m_fast_scalp(_make_1m_candles("up", last_vol=90.0))
    assert res["available"] is True
    assert res["bias"] == "BULLISH"
    assert res["fast_scalp_signal"] == "NONE"


def test_1m_insufficient_or_missing_bars_fails_soft():
    assert analyze_1m_fast_scalp(None)["available"] is False
    short = _make_1m_candles("up", n=10)
    assert analyze_1m_fast_scalp(short)["available"] is False


def test_telegram_card_displays_1m_scalp_line():
    bot = TelegramConfirmationBot.__new__(TelegramConfirmationBot)
    card = bot.format_trade_proposal_card({
        "symbol": "BTCUSD",
        "side": "buy",
        "entry_price": 75000.0,
        "stop_loss_price": 74500.0,
        "take_profit_price": 76000.0,
        "contracts": 1,
        "leverage": 25,
        "confluence": {
            "micro_1m_detail": "BULLISH_1M_SCALP (Bias: BULLISH | Vol: 1.80x)",
        },
    })
    assert "<b>1m Scalp:</b>" in card
    assert "BULLISH_1M_SCALP" in card
