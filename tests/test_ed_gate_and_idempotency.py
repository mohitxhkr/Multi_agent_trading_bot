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

    def test_gate_uses_original_points_with_compressed_display_score(self):
        from multiagent_team.strategy_agent import confluence_score
        orch = self._make_orch()
        scan = {"symbols_data": {"BTCUSD": {"directional_bias": "BULLISH",
                "macro_4h": {"regime": "MACRO_NEUTRAL"}, "macro_15m": {"macd": {"bias": "BULLISH"}}}}}
        for name, minimum in [("Trend", 93), ("FVG", 95), ("Impulse_Scalp", 95)]:
            for points in (minimum - 1, minimum):
                c = dict(symbol="BTCUSD", side="buy", strategy_name=name,
                         score=confluence_score(points), confluence_breakdown={"raw_score": points},
                         candlestick_footprints_profile={"bias": "BULLISH", "vol_ratio": 1.5})
                self.assertEqual(orch._apply_trend_orderflow_gate([c], scan), [c] if points == minimum else [])
            c["confluence_breakdown"]["raw_score"] = 140
            self.assertEqual(orch._apply_trend_orderflow_gate([c], scan), [])

    def test_ed_filter_rejects_missing_footprint_and_zero_vol_ratio_without_bypass(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "BTCUSD": {
                    "regime": "TRENDING_DOWN",
                    "macro_4h": {"regime": "MACRO_NEUTRAL"},
                    "macro_15m": {"macd": {"bias": "BEARISH"}},
                    "candlestick_footprints": {"bias": "BEARISH", "vol_ratio": 1.2},
                },
                "ETHUSD": {
                    "regime": "TRENDING_DOWN",
                    "macro_4h": {"regime": "MACRO_NEUTRAL"},
                    "macro_15m": {"macd": {"bias": "BEARISH"}},
                    "candlestick_footprints": {"bias": "BEARISH", "vol_ratio": 0.0},
                },
                "XAUUSD": {
                    "regime": "TRENDING_DOWN",
                    "macro_4h": {"regime": "MACRO_NEUTRAL"},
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

        self.assertFalse(bot._process_trade_confirmation_callback(
            "old", "confirm_prop_dup", {"id": 123456}, chat_id="123456", message_id=100))
        self.assertFalse(bot._active_trade_confirmations["prop_dup"]["event"].is_set())
        ok1 = bot._process_trade_confirmation_callback("cb_1", "confirm_prop_dup", {"id": 123456}, chat_id="123456", message_id=101)
        self.assertTrue(ok1)
        self.assertTrue(res_holder["confirmed"])
        self.assertIn("prop_dup", bot._confirmed_trade_ids)

        # Second tap on the same button must NOT re-approve or trigger a second execution
        ok2 = bot._process_trade_confirmation_callback("cb_2", "confirm_prop_dup", {"id": 123456}, chat_id="123456", message_id=101)
        self.assertFalse(ok2)
        self.assertIn("already been processed", bot.answer_callback.call_args[0][1].lower())

    def test_ed_filter_handles_malformed_and_infinite_inputs_without_crashing_batch(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "ETHUSD": {"regime": "TRENDING_DOWN", "directional_bias": "BEARISH", "macro_4h": {"regime": "MACRO_NEUTRAL"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "SOLUSD": {"regime": "TRENDING_DOWN", "directional_bias": "BEARISH", "macro_4h": {"regime": "MACRO_NEUTRAL"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "BTCUSD": {"regime": "TRENDING_DOWN", "directional_bias": "BEARISH", "macro_4h": {"regime": "MACRO_NEUTRAL"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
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

    def test_ed_filter_enforces_strict_impulse_fvg_and_non_crypto_tier1(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "BTCUSD": {"regime": "TRENDING_DOWN", "macro_4h": {"regime": "MACRO_NEUTRAL"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "ETHUSD": {"regime": "TRENDING_DOWN", "macro_4h": {"regime": "MACRO_NEUTRAL"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "XAUUSD": {"regime": "TRENDING_DOWN", "macro_4h": {"regime": "MACRO_NEUTRAL"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
            }
        }
        cands = [
            {"symbol": "BTCUSD", "side": "sell", "score": 95, "strategy_name": "Institutional_Bearish_Breakdown_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
            # IMPULSE_SCALP with vol < 1.50x rejected; vol >= 1.50x and score >= 95 passes
            {"symbol": "ETHUSD", "side": "sell", "score": 95, "strategy_name": "High_Volume_Momentum_Impulse_Scalp_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
            {"symbol": "ETHUSD", "side": "sell", "score": 95, "strategy_name": "High_Volume_Momentum_Impulse_Scalp_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.6}},
            # FVG requires score >= 95
            {"symbol": "BTCUSD", "side": "sell", "score": 95, "strategy_name": "Institutional_SMC_Bearish_FVG_Retest", "candlestick_footprints_profile": {"bias": "NEUTRAL", "delta_pct": -5.0, "vol_ratio": 1.2}},
            {"symbol": "XAUUSD", "side": "sell", "score": 95, "strategy_name": "Institutional_Bearish_Breakdown_Short", "candlestick_footprints_profile": {"bias": "BEARISH", "vol_ratio": 1.2}},
        ]
        filtered = orch._apply_trend_orderflow_gate(cands, scan_results, allow_scale_in=False)
        self.assertEqual(
            [(c["symbol"], c["strategy_name"]) for c in filtered],
            [
                ("BTCUSD", "Institutional_Bearish_Breakdown_Short"),
                ("ETHUSD", "High_Volume_Momentum_Impulse_Scalp_Short"),
                ("BTCUSD", "Institutional_SMC_Bearish_FVG_Retest"),
            ],
        )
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

        # MACRO_NEUTRAL on 4H is allowed (only opposing 4H blocks)
        scan_results["symbols_data"]["ETHUSD"]["macro_4h"]["regime"] = "MACRO_NEUTRAL"
        filtered_neut = orch._apply_trend_orderflow_gate(cands, scan_results, allow_scale_in=False)
        self.assertEqual([c["symbol"] for c in filtered_neut], ["ETHUSD"])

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

    def test_gate_allows_neutral_footprint_and_sweep_93(self):
        orch = self._make_orch()
        scan_results = {
            "symbols_data": {
                "ETHUSD": {"regime": "STRONG_DOWNTREND", "directional_bias": "BEARISH", "macro_4h": {"regime": "MACRO_BEARISH"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
                "BTCUSD": {"regime": "STRONG_DOWNTREND", "directional_bias": "BEARISH", "macro_4h": {"regime": "MACRO_BEARISH"}, "macro_15m": {"macd": {"bias": "BEARISH"}}},
            }
        }
        cands = [
            # Strong delta (-30.2%) with NEUTRAL bias + trend-aligned sweep >= 93 passes
            {"symbol": "ETHUSD", "side": "sell", "score": 93.5, "strategy_name": "Institutional_BSL_Sweep_15m", "candlestick_footprints_profile": {"bias": "NEUTRAL", "delta_pct": -10.0, "vol_ratio": 2.30}},
            # Sweep with score < 93 still rejected
            {"symbol": "BTCUSD", "side": "sell", "score": 92.0, "strategy_name": "Institutional_BSL_Sweep_15m", "candlestick_footprints_profile": {"bias": "BEARISH", "delta_pct": -40.0, "vol_ratio": 1.50}},
        ]
        filtered = orch._apply_trend_orderflow_gate(cands, scan_results, allow_scale_in=False)
        self.assertEqual([c["symbol"] for c in filtered], ["ETHUSD"])
        self.assertEqual(orch._trend_orderflow_rejections["BTCUSD"]["gate"], "TREND_ORDERFLOW_VETO")

        # MACRO_NEUTRAL on 4H is allowed (only opposing 4H blocks)
        scan_results["symbols_data"]["ETHUSD"]["macro_4h"]["regime"] = "MACRO_NEUTRAL"
        filtered_neut = orch._apply_trend_orderflow_gate(cands, scan_results, allow_scale_in=False)
        self.assertEqual([c["symbol"] for c in filtered_neut], ["ETHUSD"])

    def test_legacy_universe_cannot_bypass_entry_or_position_limits(self):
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
        self.assertEqual(res["gate_decision"],"REJECTED")
        self.assertIn("Only BTCUSD and ETHUSD",res["reason"])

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
        self.assertIn("CRITERION_3_PORTFOLIO_CONCURRENCY_EXCEEDED", dict(sres["all_failures"]))

    def test_level_breakout_alert_handles_chart_failure_without_unbound_candles(self):
        from unittest.mock import patch, mock_open

        # Pre-import the chart module (and transitively matplotlib) BEFORE the
        # patch window below. matplotlib's first import must read its matplotlibrc
        # through open(); if that first import happens inside the
        # patch("builtins.open", mock_open()) context it fails and leaves orphaned
        # matplotlib submodules in sys.modules, which then breaks every later
        # matplotlib import in the suite (order-dependent failures elsewhere).
        import src.candlestick_chart  # noqa: F401

        orch = self._make_orch()
        orch.telegram = MagicMock(enabled=True)
        orch.telegram.broadcast_message.return_value = 1
        orch.telegram_bot = MagicMock(is_configured=True)
        orch.regime_analyst.analyze_symbol = MagicMock(side_effect=RuntimeError("chart boom"))
        orch._is_counter_trend_direction = MagicMock(return_value=False)
        orch._check_exposure_posture_gate = MagicMock(return_value=None)
        orch._screen_history = MagicMock(return_value={"passed": True})
        orch._evaluate_risk = MagicMock(return_value={"gate_decision": "REJECTED", "reason": "test"})

        symbols_data = {
            "BTCUSD": {
                "mark_price": 50000.0,
                "key_levels_analysis": {
                    "is_imminent": True,
                    "proximity_status": "TESTING_BREAKOUT",
                    "breakout_level": 50100.0,
                    "distance_to_breakout_pct": 0.2,
                    "bullish_breakout_plan": {
                        "take_profit_price": 51000.0,
                        "stop_loss_price": 49500.0,
                        "planned_rr": 2.0,
                    },
                },
            }
        }
        with patch("multiagent_team.orchestrator.os.path.exists", return_value=False), \
             patch("multiagent_team.orchestrator.os.makedirs"), \
             patch("builtins.open", mock_open()):
            sent = orch.check_and_dispatch_level_breakout_alerts(symbols_data, posture_data={})

        self.assertEqual(sent, 1)
        orch._screen_history.assert_called_once()
        self.assertIsNone(orch._screen_history.call_args[0][1])

    def test_fresh_safety_handles_missing_margin_key(self):
        from unittest.mock import patch

        orch = self._make_orch()
        orch.client.india_demo_with_live_data = False
        orch.client.get_positions.return_value = {
            "success": True,
            "result": [{"symbol": "BTCUSD", "size": 1}],
        }
        orch.safety_controller.validate_and_issue_token = MagicMock(return_value={"passed": True, "token": "tok"})

        trade = {
            "symbol": "ETHUSD",
            "side": "buy",
            "entry_price": 2000.0,
            "stop_loss_price": 1995.0,
            "take_profit_price": 2020.0,
            "contracts": 1,
            "contract_value": 1.0,
            "required_margin_usd": 20.0,
            "risk_budget": 50.0,
            "estimated_liquidation_price": 1500.0,
            "exposure_posture": {"exposure_ceiling_pct": 80.0},
        }
        with patch("multiagent_team.orchestrator.fresh_quote", return_value={"mark_price": 2000.0, "ask_price": 2000.0, "bid_price": 1999.0, "spread_pct": 0.05}):
            from tests.candle_fixtures import attach_trend
            attach_trend(orch, trade)
            res = orch._fresh_safety(trade)

        self.assertTrue(res.get("passed"))

    def test_run_cycle_continues_past_declined_and_failed_eligible_trades(self):
        from unittest.mock import patch

        orch = self._make_orch()
        orch.check_and_dispatch_daily_morning_briefing = MagicMock()
        orch.check_and_dispatch_daily_market_levels = MagicMock()
        orch.emergency_controller = MagicMock()
        orch.emergency_controller.is_halted.return_value = (False, None)
        orch.telegram_bot = MagicMock(is_configured=True)
        orch.telegram = MagicMock()
        orch.trailing_stop_manager = MagicMock()
        orch.trailing_stop_manager.check_and_update_trailing_stops.return_value = []
        orch.trailing_stop_manager.get_wallet_metrics.return_value = {}
        orch.risk_gatekeeper = MagicMock()
        orch.portfolio_monitor = MagicMock()
        orch.portfolio_monitor.monitor_positions.return_value = {
            "active_count": 0,
            "total_unrealized_pnl_usd": 0.0,
            "exchange_sync_status": "OK",
        }
        orch.state_manager = MagicMock()
        orch.performance_coach = MagicMock()
        orch.news_sentiment = MagicMock()
        orch.news_sentiment.collect_market_sentiment.return_value = None
        orch.news_sentiment.dispatch_telegram_news_updates.return_value = 0

        orch.regime_analyst = MagicMock()
        orch.regime_analyst.scan_universe.return_value = {
            "overall_market_regime": "TRENDING_UP",
            "btc_adx": 25.0,
            "btc_volatility_state": "NORMAL",
            "symbols_data": {
                "BTCUSD": {"quote_valid": True, "regime": "TRENDING_UP", "macro_15m": {"macd": {"bias": "BULLISH"}}},
                "ETHUSD": {"quote_valid": True, "regime": "TRENDING_UP", "macro_15m": {"macd": {"bias": "BULLISH"}}},
            },
        }
        orch.exposure_coach = MagicMock()
        orch.exposure_coach.evaluate_market_posture.return_value = {
            "posture": "MODERATE",
            "health_score": 60,
            "breadth_pct": 60.0,
            "cash_priority": False,
        }
        orch.strategy_agent = MagicMock()
        orch.strategy_agent.find_best_candidates.return_value = [
            {"symbol": "BTCUSD", "side": "buy", "score": 95, "planned_rr_ratio": 2.0, "strategy_name": "Institutional_Breakout", "candlestick_footprints_profile": {"bias": "BULLISH", "vol_ratio": 1.2}, "entry_price": 50000.0, "stop_loss_price": 49500.0, "take_profit_price": 51000.0},
            {"symbol": "ETHUSD", "side": "buy", "score": 95, "planned_rr_ratio": 2.0, "strategy_name": "Institutional_Breakout", "candlestick_footprints_profile": {"bias": "BULLISH", "vol_ratio": 1.2}, "entry_price": 2000.0, "stop_loss_price": 1950.0, "take_profit_price": 2100.0},
        ]
        orch._apply_trend_orderflow_gate = MagicMock(side_effect=lambda cands, *a, **kw: cands)
        orch._screen_history = MagicMock(return_value={"passed": True, "win_rate_pct": 60.0, "profit_factor": 1.8, "oos_expected_value_r": 0.5, "oos_wilson_lower_pct": 55.0, "expected_value_r": 0.5})
        orch._evaluate_risk = MagicMock(side_effect=lambda c, p: {**c, "gate_decision": "APPROVED", "contracts": 1, "leverage": 10, "required_margin_usd": 10.0, "dollar_risk_usd": 5.0, "risk_pct": 0.5})
        orch._get_proposal_cooldowns = MagicMock(return_value={})
        orch._set_proposal_cooldown = MagicMock()
        orch._fresh_safety = MagicMock(return_value={"passed": True, "token": "tok"})

        # First trade declined on Telegram, second trade approved and executed
        orch.telegram_bot.request_trade_confirmation = MagicMock(side_effect=[False, True])
        orch.execution_agent = MagicMock()
        orch.execution_agent.execute_approved_trade.return_value = {
            "success": True,
            "trade_id": "T_ETH",
            "order_id": "ORD_ETH",
            "entry_price": 2000.0,
        }

        with patch.object(orch, "check_and_dispatch_level_breakout_alerts", return_value=0):
            res = orch._run_cycle(symbols=["BTCUSD", "ETHUSD"])

        self.assertEqual(res.get("status"), "SUCCESS")
        self.assertEqual(res.get("symbol"), "ETHUSD")
        self.assertEqual(orch.telegram_bot.request_trade_confirmation.call_count, 2)

        # When both fail (first declined, second exchange error), returns last failure status
        orch.telegram_bot.request_trade_confirmation = MagicMock(side_effect=[False, True])
        orch.execution_agent.execute_approved_trade.return_value = {"success": False, "error": "exchange down"}
        with patch.object(orch, "check_and_dispatch_level_breakout_alerts", return_value=0):
            res2 = orch._run_cycle(symbols=["BTCUSD", "ETHUSD"])

        self.assertEqual(res2.get("status"), "FAILED")
        self.assertEqual(res2.get("code"), "EXCHANGE_ORDER_ERROR")


if __name__ == "__main__":
    unittest.main()
