"""Offline diagnostic for trade selection. Run with python scripts/audit_trade_selection.py.

Each FAIL is a reproduced discrepancy, not a trade signal. No exchange client,
orders, messaging, or journal required. Fixed signal times isolate replay logic.
"""

import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch("dotenv.load_dotenv", return_value=False):
    from multiagent_team.data_validator import MarketDataValidator
    from multiagent_team.regime_analyst import RegimeAnalystAgent
    from multiagent_team.risk_gatekeeper import RiskGatekeeperAgent
    from multiagent_team.time_machine_agent import (
        TimeMachineAgent, align_htf_1h_to_15m, validate_candle_data,
    )


START = 1_700_006_400
SIGNALS = range(30, 875, 5)


def candles(count, seconds=900, start=START):
    return {
        "t": [start + i * seconds for i in range(count)],
        "o": [100.0] * count, "c": [100.0] * count,
        "h": [100.05] * count, "l": [99.95] * count, "v": [10.0] * count,
    }


def replay(case, side):
    bars = candles(900)
    minutes = candles(900 * 15, 60) if case == "trail" else None
    direction = 1 if side == "buy" else -1
    adverse, favorable = ("l", "h") if side == "buy" else ("h", "l")
    for i in SIGNALS:
        if case == "entry":
            # Stop on entry, target only on the following bar.
            bars[adverse][i + 1] = 100 - direction * 0.5
            bars[favorable][i + 2] = 100 + direction * 1.3
        elif case == "trail":
            # The original stop and a trailing trigger share one minute.
            # The target is never reached. Conservative replay uses the old stop.
            minute = (i + 2) * 15
            bars[adverse][i + 2] = minutes[adverse][minute] = 100 - direction * 0.5
            bars[favorable][i + 2] = minutes[favorable][minute] = 100 + direction * 1.1
        elif case == "recent":
            if i < 600 or i % 25 == 0:
                bars[favorable][i + 2] = 100 + direction * 1.3
            else:
                bars[adverse][i + 2] = 100 - direction * 0.5
        else:
            raise ValueError(case)

    setup = dict(symbol="BTCUSD", side=side, entry_price=100.0,
                 stop_loss_price=100 - direction * 0.4, take_profit_price=100 + direction * 1.2)
    agent = TimeMachineAgent(min_sample_size=20, min_oos_sample_size=1)
    with patch.object(agent, "_matches_historical_strategy", side_effect=lambda **kw: kw["i"] in SIGNALS):
        return agent.simulate_setup(setup, candles_15m=bars, candles_1m=minutes)


def checks():
    for side in ("buy", "sell"):
        for case in ("entry", "trail"):
            r = replay(case, side)
            yield (r["losses"] == len(SIGNALS) and not r["passed"],
                   f"{case} {side}: expected {len(SIGNALS)} stop exits, got "
                   f"{r['wins']} wins and {r['losses']} losses, approved={r['passed']}")

    r = replay("recent", "buy")
    windows = [w["oos_bars"] for w in r["walk_forward_windows"]]
    yield (not r["passed"] and bool(windows) and int(windows[-1].split("-")[-1]) >= 875,
           f"Newest eligible signals through bar 874, test windows {windows}, "
           f"reported OOS wins {r['oos_win_rate_pct']}%, final third 11/55 wins")

    bars = candles(100)
    hourly = candles(30, 3600, bars["t"][60])
    hourly["c"][0] = hourly["h"][0] = 777.0
    prior = align_htf_1h_to_15m(bars, hourly)["h1_closes"][30]
    yield prior != 777.0, f"Hourly feed begins at bar 60 with close 777, bar 30 sees {prior}"

    analyst = RegimeAnalystAgent(client=Mock())
    bullish = dict(current_price=110, ema_21=100, macd={"histogram": 1}, vwap=100,
                   cvd={"current_cvd": 1}, order_book_imbalance={"obi_ratio": 0.5})
    with patch.object(analyst, "analyze_symbol", return_value=bullish):
        scan = analyst.scan_universe(["BTCUSD", "ETHUSD"])
    breadth = {k: v for k, v in scan.items() if k.endswith("breadth_pct")}
    yield all(v == 100 for v in breadth.values()), f"Two bullish symbols, expected 100%: {breadth}"

    now = START + 80 * 900
    for fault in ("NaN", "gap", "duplicate"):
        bars = candles(80)
        if fault == "NaN":
            bars["c"][2] = float("nan")
        elif fault == "gap":
            bars["t"][:30] = [t - 3600 for t in bars["t"][:30]]
        else:
            bars["t"][2] = bars["t"][1]
        with patch("time.time", return_value=now):
            live = MarketDataValidator().validate_candlestick_data("BTCUSD", bars)["is_valid"]
            history = validate_candle_data(bars)[0]
        yield not (history or live), f"{fault} accepted by history={history}, live={live}"

    client = Mock()

    def get_candles(symbol, resolution, **kwargs):
        step = MarketDataValidator.RESOLUTION_SECONDS[resolution]
        return {"success": True, "result": candles(100, step, now - 99 * step)}

    client.get_candles.side_effect = get_candles
    client.get_orderbook.return_value = {"success": False}
    client.get_ticker.return_value = {
        "success": True, "result": {"mark_price": "100", "spot_price": "100",
                                    "quotes": {"best_bid": "100", "best_ask": "100.5"}},
    }
    with patch("time.time", return_value=now + 1):
        analysis = RegimeAnalystAgent(client=client).analyze_symbol("BTCUSD")
    spread = analysis.get("spread_pct")
    yield spread == 0.5, f"Nested ticker quotes imply 0.5% spread, scanner returned {spread}"
    last = analysis["_raw_candles_15m"]["t"][-1]
    yield last + 900 <= now + 1, f"Last 15m candle age at strategy input: {now + 1 - last}s"

    # Exercise the risk checks separately with a valid, mocked backtest decision.
    client.get_wallet_balances.return_value = {
        "success": True, "result": [{"asset_symbol": "USD", "balance": 100}],
    }
    client.get_product_info.return_value = {
        "contract_value": "0.001", "lot_size": "1", "maintenance_margin_rate": 0.01,
    }
    client.get_max_leverage.return_value = 50
    risk = Mock(max_risk_per_trade_pct=0.01, max_dollar_risk_per_trade=25,
                max_allowed_leverage=50, min_reward_to_risk=2)
    risk.check_circuit_breaker.return_value = {"can_trade": True}
    gate = RiskGatekeeperAgent(client, risk, max_portfolio_open_risk_usd=50)
    setup = dict(symbol="BTCUSD", side="buy", entry_price=70000, stop_loss_price=69650,
                 take_profit_price=70875, spread_pct=0.01,
                 time_machine={"passed": True, "win_rate_pct": 60, "expected_value_r": 0.4})
    for positions_ok, boost in [(True, 1.0), (False, 1.0), (True, 1.5)]:
        client.get_positions.return_value = {"success": positions_ok, "result": []}
        with patch.object(gate, "_calculate_past_success_boost", return_value=(boost, "fixture")):
            decision = gate.evaluate_candidate(setup.copy())
        approved = decision["gate_decision"] == "APPROVED"
        amount = decision.get("dollar_risk_usd")
        if not positions_ok:
            ok = not approved
        elif boost == 1:
            ok = approved and 0 < amount <= 1.0
        else:
            ok = not approved or 0 < amount <= 1.0
        yield ok, (f"Positions available={positions_ok}, boost={boost}, max risk $1.00, "
                   f"approved={approved}, reported risk={amount}")


if __name__ == "__main__":
    failures = 0
    for passed, detail in checks():
        print("PASS" if passed else "FAIL", detail)
        failures += int(not passed)
    print(f"{failures} discrepancies")
    sys.exit(int(failures > 0))
