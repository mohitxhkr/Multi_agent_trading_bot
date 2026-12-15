import unittest
from unittest.mock import MagicMock

from multiagent_team.orchestrator import MultiAgentTradingOrchestrator


class TestSharedEDGateAndCooldown(unittest.TestCase):
    def _make_orch(self):
        client = MagicMock()
        client.get_wallet_balances.return_value = {
            "success": True,
            "result": [{"asset_symbol": "USDT", "balance": 1000.0, "available_balance": 900.0}],
        }
        client.get_positions.return_value = {"success": True, "result": []}
        orch = MultiAgentTradingOrchestrator(client=client, symbols=["BTCUSD", "ETHUSD"], interactive=False)
        orch.system_monitor.record_trade_rejection = MagicMock()
        return orch

    def test_ed_filter_rejects_missing_footprint_and_zero_vol_ratio_without_bypass(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "BTCUSD": {
                    "regime": "TRENDING_DOWN",
                    "macro_15m": {"macd": {"bias": "BEARISH"}},
                    "candlestick_footprints": {"bias": "BEARISH", "vol_ratio": 1.2},
                },
                "ETHUSD": {
                    "regime": "TRENDING_DOWN",
                    "macro_15m": {"macd": {"bias": "BEARISH"}},
                    "candlestick_footprints": {"bias": "BEARISH", "vol_ratio": 0.0},
                },
                "XAUUSD": {
                    "regime": "TRENDING_DOWN",
                    "macro_15m": {"macd": {"bias": "BEARISH"}},
                    "candlestick_footprints": {"bias": "BEARISH", "vol_ratio": 1.1},
                },
            }
        }
        cands = [
            # Valid BTCUSD E+D candidate
            {
                "symbol": "BTCUSD",
                "side": "sell",
                "score": 95,
                "strategy_name": "Institutional_Bearish_Breakdown_Short",
                "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2},
            },
            # ETHUSD has vol_ratio == 0.0 (must NOT be coerced to 1.0!)
            {
                "symbol": "ETHUSD",
                "side": "sell",
                "score": 95,
                "strategy_name": "Institutional_Bearish_Breakdown_Short",
                "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 0.0},
            },
            # XAUUSD is missing candlestick_footprints_profile (must be rejected individually)
            {
                "symbol": "XAUUSD",
                "side": "sell",
                "score": 95,
                "strategy_name": "Institutional_Bearish_Breakdown_Short",
            },
            # Explicit scale-in is preserved
            {
                "symbol": "SOLUSD",
                "side": "sell",
                "score": 80,
                "is_scale_in": True,
                "strategy_name": "ScaleIn_Pyramid_SELL",
            },
        ]

        filtered = orch._apply_trend_orderflow_gate(cands, scan_results, allow_scale_in=True)
        syms = [c["symbol"] for c in filtered]
        self.assertEqual(syms, ["BTCUSD", "SOLUSD"])
        self.assertEqual(orch._trend_orderflow_rejections["ETHUSD"]["gate"], "TREND_ORDERFLOW_VETO")
        self.assertEqual(orch._trend_orderflow_rejections["XAUUSD"]["gate"], "MISSING_FOOTPRINT_DATA")

    def test_duplicate_telegram_approval_is_rejected_idempotently(self):
        import threading
        import time
        from src.telegram_bot import TelegramConfirmationBot

        bot = TelegramConfirmationBot(bot_token="fake_token", chat_id="123456")
        ev = threading.Event()
        res_holder = {"confirmed": False}
        bot._active_trade_confirmations["prop_dup"] = {
            "symbol": "BTCUSD",
            "entry": 50000.0,
            "nonce": "nonce123",
            "expiry_timestamp": time.time() + 300,
            "event": ev,
            "result": res_holder,
            "trade_spec": {"symbol": "BTCUSD", "side": "sell", "entry_price": 50000.0, "stop_loss_price": 50400.0, "take_profit_price": 49200.0},
            "msg_id": 101,
            "target_chat": "123456",
            "proposal_text": "test",
            "param_signature": "BTCUSD:sell:50000:50400:49200",
            "client": None,
        }
        bot.answer_callback = MagicMock()
        bot.edit_message_text = MagicMock(return_value=True)
        bot.send_message = MagicMock(return_value=True)

        ok1 = bot._process_trade_confirmation_callback("cb_1", "confirm_prop_dup", {"id": 123456}, chat_id="123456")
        self.assertTrue(ok1)
        self.assertTrue(res_holder["confirmed"])
        self.assertIn("prop_dup", bot._confirmed_trade_ids)

        # Second tap on the same button must NOT re-approve or trigger a second execution
        ok2 = bot._process_trade_confirmation_callback("cb_2", "confirm_prop_dup", {"id": 123456}, chat_id="123456")
        self.assertFalse(ok2)
        self.assertIn("already been processed", bot.answer_callback.call_args[0][1].lower())

    def test_ed_filter_handles_malformed_and_infinite_inputs_without_crashing_batch(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "ETHUSD": {"regime": "TRENDING_DOWN", "directional_bias": "BEARISH", "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "SOLUSD": {"regime": "TRENDING_DOWN", "directional_bias": "BEARISH", "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "BTCUSD": {"regime": "TRENDING_DOWN", "directional_bias": "BEARISH", "macro_15m": {"macd": {"bias": "BEARISH"}}},
            }
        }
        cands = [
            {
                "symbol": "ETHUSD",
                "side": "sell",
                "score": "not-a-number",
                "strategy_name": "Institutional_Bearish_Breakdown_Short",
                "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2},
            },
            {
                "symbol": "SOLUSD",
                "side": "sell",
                "score": float("inf"),
                "strategy_name": "Institutional_Bearish_Breakdown_Short",
                "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2},
            },
            {
                "symbol": "BTCUSD",
                "side": "sell",
                "score": 95,
                "strategy_name": "Institutional_Bearish_Breakdown_Short",
                "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2},
            },
        ]
        filtered = orch._apply_trend_orderflow_gate(cands, scan_results)
        self.assertEqual([c["symbol"] for c in filtered], ["BTCUSD"])
        self.assertEqual(orch._trend_orderflow_rejections["ETHUSD"]["gate"], "INVALID_SETUP_METRICS")
        self.assertEqual(orch._trend_orderflow_rejections["SOLUSD"]["gate"], "INVALID_SETUP_METRICS")

    def test_ed_filter_excludes_scalp_fvg_and_non_crypto_tier1(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "BTCUSD": {"regime": "TRENDING_DOWN", "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "ETHUSD": {"regime": "TRENDING_DOWN", "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "XAUUSD": {"regime": "TRENDING_DOWN", "macro_15m": {"macd": {"bias": "BEARISH"}}},
            }
        }
        cands = [
            {"symbol": "BTCUSD", "side": "sell", "score": 95, "strategy_name": "Institutional_Bearish_Breakdown_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
            {"symbol": "ETHUSD", "side": "sell", "score": 95, "strategy_name": "High_Volume_Momentum_Impulse_Scalp_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
            {"symbol": "BTCUSD", "side": "sell", "score": 95, "strategy_name": "Institutional_SMC_Bearish_FVG_Retest", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
            {"symbol": "XAUUSD", "side": "sell", "score": 95, "strategy_name": "Institutional_Bearish_Breakdown_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
        ]
        filtered = orch._apply_trend_orderflow_gate(cands, scan_results, allow_scale_in=False)
        self.assertEqual([c["symbol"] for c in filtered], ["BTCUSD"])
        self.assertEqual(filtered[0]["strategy_name"], "Institutional_Bearish_Breakdown_Short")
        self.assertEqual(orch._trend_orderflow_rejections["ETHUSD"]["gate"], "TREND_ORDERFLOW_VETO")
        self.assertEqual(orch._trend_orderflow_rejections["XAUUSD"]["gate"], "TREND_ORDERFLOW_VETO")

    def test_ed_filter_enforces_4h_macro_alignment(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "BTCUSD": {"regime": "TRENDING_DOWN", "macro_4h": {"regime": "MACRO_BULLISH"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "ETHUSD": {"regime": "TRENDING_DOWN", "macro_4h": {"regime": "MACRO_BEARISH"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
            }
        }
        cands = [
            {"symbol": "BTCUSD", "side": "sell", "score": 95, "strategy_name": "Institutional_Bearish_Breakdown_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
            {"symbol": "ETHUSD", "side": "sell", "score": 95, "strategy_name": "Institutional_Bearish_Breakdown_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
        ]
        filtered = orch._apply_trend_orderflow_gate(cands, scan_results, allow_scale_in=False)
        self.assertEqual([c["symbol"] for c in filtered], ["ETHUSD"])
        self.assertEqual(orch._trend_orderflow_rejections["BTCUSD"]["gate"], "TREND_ORDERFLOW_VETO")

    def test_tuned_normal_and_volatility_buffer_trailing_levels(self):
        from src.trade_policy import trailing_levels

        # Below 1.2R: no trail in either mode
        self.assertEqual(trailing_levels(1.10, 0, 100.0, 1.0, volatile=False), (0, None, None))
        self.assertEqual(trailing_levels(1.10, 0, 100.0, 1.0, volatile=True), (0, None, None))

        # Stage 1 at >= 1.2R: Normal -> fee-adjusted BE, Volatile -> -0.15R
        s1_norm = trailing_levels(1.25, 0, 100.0, 1.0, volatile=False)
        self.assertEqual(s1_norm[0], 1)
        self.assertGreater(s1_norm[1], 0.0)
        self.assertEqual(trailing_levels(1.25, 0, 100.0, 1.0, volatile=True), (1, -0.15, None))

        # Stage 2 at >= 1.6R: Normal -> +0.60R, Volatile -> +0.40R (no TP extension at 1:2)
        self.assertEqual(trailing_levels(1.65, 1, 100.0, 1.0, volatile=False), (2, 0.60, None))
        self.assertEqual(trailing_levels(1.65, 1, 100.0, 1.0, volatile=True), (2, 0.40, None))

    def test_gate_allows_neutral_footprint_with_strong_delta_and_trend_aligned_sweep_96(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "ETHUSD": {"regime": "STRONG_DOWNTREND", "directional_bias": "BEARISH", "macro_4h": {"regime": "MACRO_BEARISH"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "BTCUSD": {"regime": "STRONG_DOWNTREND", "directional_bias": "BEARISH", "macro_4h": {"regime": "MACRO_BEARISH"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
            }
        }
        cands = [
            # Strong delta (-30.2%) with NEUTRAL bias + trend-aligned sweep >= 96 passes
            {"symbol": "ETHUSD", "side": "sell", "score": 97.09, "strategy_name": "Institutional_BSL_Sweep_15m", "candlestick_footprints_profile": {"bias": "NEUTRAL", "delta_pct": -30.2, "vol_ratio": 2.30}},
            # Sweep with score < 96 still rejected
            {"symbol": "BTCUSD", "side": "sell", "score": 94.0, "strategy_name": "Institutional_BSL_Sweep_15m", "candlestick_footprints_profile": {"bias": "BEARISH", "delta_pct": -40.0, "vol_ratio": 1.50}},
        ]
        filtered = orch._apply_trend_orderflow_gate(cands, scan_results, allow_scale_in=False)
        self.assertEqual([c["symbol"] for c in filtered], ["ETHUSD"])
        self.assertEqual(orch._trend_orderflow_rejections["BTCUSD"]["gate"], "TREND_ORDERFLOW_VETO")

    def test_no_two_position_concurrency_block_in_risk_and_safety(self):
        from multiagent_team.risk_gatekeeper import RiskGatekeeperAgent
        from multiagent_team.deterministic_safety_controller import DeterministicSafetyController
        from src.risk_manager import RiskManager

        mock_client = MagicMock()
        mock_client.get_wallet_balance.return_value = {
            "success": True,
            "result": [{"asset_symbol": "USDT", "balance": "500.0", "available_balance": "400.0"}],
        }
        mock_client.get_positions.return_value = {
            "success": True,
            "result": [
                {"symbol": "BTCUSD", "size": -2, "margin": "10.0", "unrealized_pnl": "1.0"},
                {"symbol": "ETHUSD", "size": -10, "margin": "10.0", "unrealized_pnl": "1.0"},
            ],
        }
        mock_client.get_product_info.return_value = {"contract_value": "1.0", "lot_size": 1}

        gate = RiskGatekeeperAgent(client=mock_client, risk_manager=RiskManager())
        gate.risk_manager.check_circuit_breaker = MagicMock(return_value={"can_trade": True})
        res = gate.evaluate_candidate(
            {"symbol": "SOLUSD", "side": "sell", "entry_price": 100.0, "stop_loss_price": 102.0, "take_profit_price": 96.0},
            {"posture": "AGGRESSIVE_SELECTIVE", "max_allowed_positions": 2},
        )
        self.assertNotIn("concurrency", str(res.get("reason", "")).lower())
        self.assertNotIn("correlated", str(res.get("reason", "")).lower())

        safety = DeterministicSafetyController()
        sres = safety.validate_and_issue_token(
            trade_setup={
                "symbol": "SOLUSD",
                "side": "sell",
                "entry_price": 100.0,
                "stop_loss_price": 102.0,
                "take_profit_price": 96.0,
                "contracts": 1,
                "leverage": 5,
                "required_margin_usd": 20.0,
                "dollar_risk_usd": 2.0,
            },
            account_equity=500.0,
            active_positions=mock_client.get_positions()["result"],
        )
        self.assertNotIn("CRITERION_3_PORTFOLIO_CONCURRENCY_EXCEEDED", str(sres.get("failure_code", "")))


if __name__ == "__main__":
    unittest.main()
