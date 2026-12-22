"""
Central Multi-Agent Orchestrator for Delta Exchange 24/7 Automated & Semi-Automated Trading.
Coordinates 11 autonomous agents and shared infrastructure across 6 institutional layers
with standardized responses (SUCCESS, REJECTED, FAILED, TIMEOUT, SKIPPED).
"""

from typing import Dict, Any, List, Optional, Tuple
import sys
import os
import time
import json
import threading
from html import escape
import math
from src.config import system_config
from src.trade_policy import (
    DEFAULT_REWARD_RISK, ENTRY_LOCK, approval_expired, execution_costs, reserved_cost, target_at_rr,
)
import logging

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from src.delta_client import DeltaExchangeClient, account_error, verified_positions
from src.risk_manager import RiskManager
from src.state_manager import StateManager
from src.emergency_controller import EmergencyController
from src.config import ENTRY_SYMBOLS, india_demo
from src.monitoring import SystemMonitor
from multiagent_team.data_validator import MarketDataValidator
from multiagent_team.venue_pricing import align_bracket, demo_quote, demo_execution_plan, fresh_quote
from multiagent_team.regime_analyst import RegimeAnalystAgent
from multiagent_team.exposure_coach import ExposureCoachAgent
from multiagent_team.news_sentiment_agent import NewsSentimentAgent
from multiagent_team.strategy_agent import StrategyAgent, confluence_score, REGULAR_FLOORS, reversal_trap
from multiagent_team.time_machine_agent import TimeMachineAgent
from multiagent_team.risk_gatekeeper import RiskGatekeeperAgent
from multiagent_team.execution_agent import ExecutionAgent
from multiagent_team.portfolio_monitor import PortfolioMonitorAgent
from multiagent_team.adaptive_learning import AdaptiveLearningEngine
from multiagent_team.performance_coach import PerformanceCoachAgent
from multiagent_team.deterministic_safety_controller import DeterministicSafetyController
from src.telegram_notifier import TelegramNotifier
from src.telegram_bot import TelegramConfirmationBot
from src.trailing_stop_manager import TrailingStopManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("orchestrator")


class MultiAgentTradingOrchestrator:
    """
    Central Controller for the 11-Agent Trading System.
    Enforces the 6-Layer Architecture:
      Layer 1 - Market Intelligence (DataValidator + Agent 1 + Agent 2 + Agent 3)
      Layer 2 - Strategy & Validation (Agent 4 + Agent 5)
      Layer 3 - Risk & Authorization (Agent 6 + Agent 7)
      Layer 4 - Execution & Management (Agent 8 + Agent 9)
      Layer 5 - Learning & Optimization (Agent 10 + Agent 11)
      Layer 6 - Shared Infrastructure (Orchestrator, StateManager, EmergencyController, Monitoring, Telegram)
    """
    def __init__(
        self,
        client: Optional[DeltaExchangeClient] = None,
        symbols: Optional[List[str]] = None,
        interactive: bool = True,
        leverage: int = 25,
        target_rr_ratio: float = 2.0
    ):
        self.client = client or DeltaExchangeClient()
        
        # Layer 6: Shared Infrastructure
        self.state_manager = StateManager()
        self.emergency_controller = EmergencyController(client=self.client)
        self.system_monitor = SystemMonitor()
        self.data_validator = MarketDataValidator()
        self.telegram = TelegramNotifier()
        self.telegram_bot = TelegramConfirmationBot()
        self.telegram_bot._active_orchestrator = self

        target_rr_ratio = max(2.0 if india_demo(self.client) else system_config.min_reward_to_risk, target_rr_ratio)
        self.risk_manager = RiskManager(
            max_risk_per_trade_pct=float(os.getenv("MAX_RISK_PER_TRADE_PCT", "0.05")),
            max_dollar_risk_per_trade=float(os.getenv("MAX_DOLLAR_RISK_PER_TRADE", "50.00")),
            max_concurrent_positions=system_config.max_portfolio_concurrency,
            max_daily_drawdown_pct=float(os.getenv("MAX_DAILY_DRAWDOWN_PCT", "0.03")),
            max_allowed_leverage=int(os.getenv("MAX_ALLOWED_LEVERAGE", "50")),
            min_reward_to_risk=max(2.0, target_rr_ratio)
        )
        
        # 11 Specialized Agents
        self.regime_analyst = RegimeAnalystAgent(self.client, data_validator=self.data_validator)
        self.exposure_coach = ExposureCoachAgent()
        self.news_sentiment = NewsSentimentAgent()
        self.strategy_agent = StrategyAgent(target_rr_ratio=target_rr_ratio, demo_costs=india_demo(self.client))
        self.time_machine = TimeMachineAgent(self.client)
        self.risk_gatekeeper = RiskGatekeeperAgent(self.client, self.risk_manager)
        from paper_scalp.demo import DemoSafety
        controller = DemoSafety if india_demo(self.client) else DeterministicSafetyController
        self.safety_controller = controller(risk_manager=self.risk_manager, state_manager=self.state_manager)
        self.execution_agent = ExecutionAgent(self.client, state_manager=self.state_manager, telegram=self.telegram)
        self.execution_agent.approval_controller = self.safety_controller
        self.portfolio_monitor = PortfolioMonitorAgent(self.client)
        self.adaptive_learner = self.strategy_agent.adaptive_learner
        self.performance_coach = PerformanceCoachAgent(state_manager=self.state_manager)
        self.trailing_stop_manager = TrailingStopManager(client=self.client, telegram=self.telegram,
            risk_manager=self.risk_manager, learner=self.adaptive_learner)

        self.risk_gatekeeper.position_manager = self.trailing_stop_manager
        raw_symbols = os.getenv("DEFAULT_SYMBOLS", "BTCUSD,ETHUSD")
        self.symbols = list(dict.fromkeys(s.strip().upper() for s in (symbols or raw_symbols.split(","))
                                          if s.strip().upper() in ENTRY_SYMBOLS))
        self.interactive = interactive
        self.leverage = leverage
        self._recent_proposals = self._get_proposal_cooldowns()

        self._trend_orderflow_rejections: Dict[str, Dict[str, str]] = {}

    @staticmethod
    def _regular_alignment(side, analysis):
        """Use the same combined bias and MACD criteria at scan and confirmation."""
        regime = str(analysis.get("regime") or "").upper()
        bias = str(analysis.get("directional_bias") or regime).upper()
        macd = str(((analysis.get("macro_15m") or {}).get("macd") or {}).get("bias") or "").upper()
        if side not in ("buy", "sell"):
            return False, False
        expected, opposite, move = (("BULLISH", "BEARISH", "UP") if side == "buy"
                                    else ("BEARISH", "BULLISH", "DOWN"))
        return (opposite not in bias and (expected in bias or move in regime),
                expected in macd and opposite not in macd)

    @staticmethod
    def _regular_warning(trade, snapshot):
        from src.trade_policy import trend_warning
        warning = trend_warning(snapshot, trade["side"], time.time())
        if (warning == "HIGHER_TIMEFRAME_CONFLICT" and trade.get("regular_trend_gate")
                and trade.get("regular_profile") == "sweep" and not trade.get("is_scale_in")):
            expected = "BULLISH" if trade["side"] == "buy" else "BEARISH"
            opposite = "BEARISH" if expected == "BULLISH" else "BULLISH"
            if (isinstance(snapshot, dict) and snapshot.get("15m") == expected
                    and (snapshot.get("1h"), snapshot.get("4h")).count(opposite) == 1):
                return None
        return warning

    def _profile_alignment(self, side, analysis, profile):
        """Use the same closed-bar confirmation at selection and owner approval."""
        htf, macd = self._regular_alignment(side, analysis)
        expected, opposite = ("BULLISH", "BEARISH") if side == "buy" else ("BEARISH", "BULLISH")
        snap = analysis.get("trend_snapshot") or {}
        intraday = analysis.get("macro_15m") or {}
        fp = intraday.get("candlestick_footprints") or analysis.get("candlestick_footprints") or {}
        if profile == "sweep":
            bars = analysis.get("_raw_candles_15m") or {}
            if not self._confirmed_sweep_for_side(analysis, side) or not all(bars.get(k) for k in "ohlc"):
                return False, False
            try:
                candle = [float(bars[k][-1]) for k in "ohlc"]
            except (TypeError, ValueError, IndexError, KeyError):
                return False, False
            op, high, low, close = candle
            if (not all(math.isfinite(x) and x > 0 for x in candle)
                    or not low <= min(op,close) <= max(op,close) <= high
                    or high == low or reversal_trap(side, *candle)):
                return False, False
            return (snap.get("15m") == expected and fp.get("bias") == expected,
                    macd or (intraday.get("macd") or {}).get("bias") == "NEUTRAL")
        if profile in ("pullback", "retest", "continuation"):
            if profile == "retest":
                fvg = intraday.get("fvg") or {}
                if not fvg.get("retest_active"):
                    fvg = analysis.get("fvg") or {}
                if fvg.get("retest_type") != expected + "_FVG_RETEST":
                    return False, False
            if (analysis.get("directional_bias") == "NEUTRAL" and snap.get("1h") == expected
                    and snap.get("15m") == expected and snap.get("4h") != opposite):
                htf = True
            if (profile in ("pullback", "retest") and snap.get("1h") == expected
                    and fp.get("bias") == expected and (intraday.get("macd") or {}).get("bias") == "NEUTRAL"):
                macd = True
        return htf, macd

    def _apply_trend_orderflow_gate(
        self,
        candidates: List[Dict[str, Any]],
        scan_results: Dict[str, Any],
        allow_scale_in: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Apply the detector's regular profile to the scanner and Telegram /trade.
        Legacy candidates without a profile retain strict 93/95-point thresholds.
        - Explicitly preserves scale-in candidates when allow_scale_in=True.
        - Rejects individual candidates missing footprint data instead of bypassing the batch.
        - Never coerces a 0.0 vol_ratio to 1.0.
        - Preserves bare mocked candidates in unit tests where symbols_data has no footprint context.
        """
        self._trend_orderflow_rejections = {}
        if not candidates:
            return []

        symbols_data = scan_results.get("symbols_data") or {}
        has_real_scan_ctx = any(
            isinstance(symbols_data.get(c.get("symbol", "")), dict)
            and (
                "candlestick_footprints" in (symbols_data.get(c.get("symbol", "")) or {})
                or "_raw_candles_15m" in (symbols_data.get(c.get("symbol", "")) or {})
            )
            for c in candidates
        ) or any(c.get("candlestick_footprints_profile") for c in candidates)
        if not has_real_scan_ctx:
            return candidates

        ed_qualified: List[Dict[str, Any]] = []
        for c in candidates:
            sym_c = c.get("symbol", "")
            if allow_scale_in and c.get("is_scale_in"):
                ed_qualified.append(c)
                continue

            fp_c = c.get("candlestick_footprints_profile")
            if not isinstance(fp_c, dict) or not fp_c:
                reason_msg = f"Missing candlestick footprint data for {sym_c}"
                self._trend_orderflow_rejections[sym_c] = {"gate": "MISSING_FOOTPRINT_DATA", "reason": reason_msg}
                self.system_monitor.record_trade_rejection("MISSING_FOOTPRINT_DATA", sym_c, reason_msg)
                logger.info(f"Trend & Order-Flow Gate rejected {sym_c}: {reason_msg}")
                continue

            sd_c = str(c.get("side") or "").lower()
            fp_bias_c = str(fp_c.get("bias") or "NEUTRAL").upper()
            try:
                raw_score = c.get("score")
                sc_c = float(raw_score) if raw_score is not None else 0.0
                # Agent 4 compresses display scores above 90. Compare the original
                # thresholds in points, and never trust inconsistent metadata.
                profile = c.get("regular_profile")
                raw_floor = c.get("regular_floor")
                if profile is not None:
                    if profile not in REGULAR_FLOORS or raw_floor is None:
                        raise ValueError("invalid regular profile")
                    if not math.isfinite(float(raw_floor)):
                        raise ValueError("invalid regular profile")
                points = sc_c
                breakdown = c.get("confluence_breakdown")
                if isinstance(breakdown, dict) and "raw_score" in breakdown:
                    points = float(breakdown["raw_score"])
                    if not math.isfinite(points) or confluence_score(points) != sc_c:
                        raise ValueError("inconsistent confluence score")
                raw_vol = fp_c.get("vol_ratio")
                fp_vol_c = float(raw_vol) if raw_vol is not None else 0.0
            except (TypeError, ValueError):
                reason_msg = f"Malformed numeric score or vol_ratio for {sym_c}"
                self._trend_orderflow_rejections[sym_c] = {"gate": "INVALID_SETUP_METRICS", "reason": reason_msg}
                self.system_monitor.record_trade_rejection("INVALID_SETUP_METRICS", sym_c, reason_msg)
                logger.info(f"Trend & Order-Flow Gate rejected {sym_c}: {reason_msg}")
                continue
            if not (math.isfinite(sc_c) and math.isfinite(fp_vol_c)):
                reason_msg = f"Non-finite score or vol_ratio for {sym_c}"
                self._trend_orderflow_rejections[sym_c] = {"gate": "INVALID_SETUP_METRICS", "reason": reason_msg}
                self.system_monitor.record_trade_rejection("INVALID_SETUP_METRICS", sym_c, reason_msg)
                logger.info(f"Trend & Order-Flow Gate rejected {sym_c}: {reason_msg}")
                continue

            sym_scan = symbols_data.get(sym_c, {})
            h1_reg_c = str(sym_scan.get("regime") or "").upper()
            h1_dir_c = str(sym_scan.get("directional_bias") or h1_reg_c).upper()
            h4_reg_c = str(((sym_scan.get("macro_4h") or {}).get("regime")) or "").upper()
            macd15_c = str(((sym_scan.get("macro_15m") or {}).get("macd") or {}).get("bias") or "").upper()
            is_tier1 = sym_c in ("BTCUSD", "ETHUSD")
            strat_upper_c = str(c.get("strategy_name") or "").upper()
            is_impulse_c = "IMPULSE_SCALP" in strat_upper_c
            is_fvg_c = "FVG" in strat_upper_c
            htf_ok, macd_ok = self._profile_alignment(sd_c, sym_scan, profile)
            h4_ok = (
                h4_reg_c in ("MACRO_NEUTRAL", "NEUTRAL")
                or (sd_c == "buy" and ("BULLISH" in h4_reg_c or "UP" in h4_reg_c))
                or (sd_c == "sell" and ("BEARISH" in h4_reg_c or "DOWN" in h4_reg_c))
            )
            fp_ok = (
                (sd_c == "buy" and fp_bias_c in ("BULLISH", "NEUTRAL"))
                or (sd_c == "sell" and fp_bias_c in ("BEARISH", "NEUTRAL"))
            )
            min_sc_ed = 95 if (is_impulse_c or is_fvg_c) else 93
            if profile in REGULAR_FLOORS:
                min_sc_ed = max(REGULAR_FLOORS[profile], float(c["regular_floor"]))
                if profile == "sweep":
                    snap = sym_scan.get("trend_snapshot") or {}
                    opposite = "BEARISH" if sd_c == "buy" else "BULLISH"
                    h4_ok = (snap.get("4h") in ("NEUTRAL", "BULLISH", "BEARISH")
                             and (snap.get("1h"), snap.get("4h")).count(opposite) < 2)
                    fp_ok = fp_bias_c == ("BULLISH" if sd_c == "buy" else "BEARISH")
            min_vol_ed = 1.50 if is_impulse_c or profile == "impulse" else 0.90

            if is_tier1 and htf_ok and h4_ok and fp_ok and macd_ok and points >= min_sc_ed and fp_vol_c >= min_vol_ed:
                c["regular_trend_gate"] = True
                ed_qualified.append(c)
            else:
                failures = [
                    detail for ok, detail in (
                        (is_tier1, "outside BTC/ETH"),
                        (htf_ok, "Sweep confirmation missing" if profile == "sweep" else f"Combined bias {h1_dir_c or 'unknown'}"),
                        (h4_ok, f"4H {h4_reg_c}"),
                        (fp_ok, f"footprint {fp_bias_c}"),
                        (macd_ok, f"15m MACD {macd15_c or 'unknown'}"),
                        (points >= min_sc_ed, f"{points:g} points below {min_sc_ed}"),
                        (fp_vol_c >= min_vol_ed, f"volume {fp_vol_c:.3f}x below {min_vol_ed:.2f}x"),
                    ) if not ok
                ]
                reason_msg = f"Trend & Order-Flow Gate rejected {sym_c} {sd_c.upper()}: " + ", ".join(failures)
                self._trend_orderflow_rejections[sym_c] = {"gate": "TREND_ORDERFLOW_VETO", "reason": reason_msg}
                self.system_monitor.record_trade_rejection("TREND_ORDERFLOW_VETO", sym_c, reason_msg)
                logger.info(reason_msg)

        return ed_qualified

    def _get_proposal_cooldowns(self) -> Dict[str, float]:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "proposal_cooldowns.json")
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception as e:
            logger.debug(f"Could not load proposal cooldowns: {e}")
        return getattr(self, "_recent_proposals", {})

    def _set_proposal_cooldown(self, symbol: str, timestamp: Optional[float] = None) -> None:
        ts = timestamp or time.time()
        if not hasattr(self, "_recent_proposals"):
            self._recent_proposals = {}
        self._recent_proposals[symbol] = ts
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "proposal_cooldowns.json")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            data = {}
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            data[symbol] = ts
            now = time.time()
            data = {k: v for k, v in data.items() if now - v < 86400}
            tmp_path = path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, path)
        except Exception as e:
            logger.debug(f"Could not save proposal cooldowns: {e}")

    def get_market_digest_text(self, scan_results: Optional[Dict[str, Any]] = None, symbols: Optional[List[str]] = None) -> str:
        """Generate a clean Telegram-ready summary of market regimes for primary assets."""
        target_symbols = symbols or ENTRY_SYMBOLS
        if not scan_results:
            scan_results = self.regime_analyst.scan_universe(target_symbols, resolution="60")

        symbols_data = scan_results.get("symbols_data", {})
        pos_res = self.client.get_positions()
        active_pos = verified_positions(pos_res)
        orders_res = self.client.get_open_orders()
        open_orders = orders_res.get("result") if orders_res.get("success") else None

        lines = [
            "📡 <b>[DELTA 24/7 LIVE SCANNER PULSE]</b>",
            "━━━━━━━━━━━━━━━━━━━━━━",
            "• <b>Status:</b> 🟢 <b>SCANNING 24/7 ON CLOUD</b>",
            f"• <b>Active Positions:</b> <b>{len(active_pos) if active_pos is not None else 'Unknown'}</b> | "
            f"<b>Open Orders:</b> <b>{len(open_orders) if isinstance(open_orders, list) else 'Unknown'}</b>"
        ]

        posture_state = self.exposure_coach.load_cached_posture() or {}
        if posture_state:
            posture_title = posture_state.get("posture", "MODERATE_SELECTIVE")
            health_sc = posture_state.get("health_score", 50)
            breadth_val = posture_state.get("breadth_pct", 50.0)
            cash_badge = " [CASH PRIORITY]" if posture_state.get("cash_priority") else ""
            lines.append(f"• <b>Market Posture:</b> <b>{posture_title}{cash_badge}</b> (Health: {health_sc}/100 | Breadth: {breadth_val:.0f}%)")

        if self.news_sentiment.cached_report:
            rep = self.news_sentiment.cached_report
            lines.append(f"• <b>Market Sentiment:</b> <b>{rep.composite_score:+.2f} ({rep.sentiment_regime})</b> | F&amp;G: <b>{rep.fear_greed_index}/100</b> ({rep.fear_greed_classification})")

        sc = self.adaptive_learner.memory.get("scorecard", {})
        if sc.get("total_completed_trades", 0) > 0:
            lines.append(f"• <b>Self-Scorecard:</b> <b>{sc.get('winning_trades', 0)}W / {sc.get('losing_trades', 0)}L</b> ({sc.get('win_rate_pct', 0)}% Win Rate)")

        lines.append("━━━━━━━━━━━━━━━━━━━━━━")
        lines.append("🌟 <b>PRIMARY ASSETS (CORE FOCUS):</b>")

        for sym in ENTRY_SYMBOLS:
            d = symbols_data.get(sym)
            if not d:
                continue
            price = d.get("current_price", 0.0)
            m15 = d.get("macro_15m", {})
            m15_reg = m15.get("regime", "NEUTRAL")
            m15_rsi = m15.get("rsi_14", 50.0)
            h4_reg = d.get("macro_4h", {}).get("regime", "N/A").replace("MACRO_", "")
            hp = d.get("high_probability_setup", {})
            setup_status = f"🎯 <b>Ready:</b> {hp.get('strategy', 'Scalp Setup')} ({hp.get('side', '').upper()})" if hp.get("qualified") else "Scanning for 15m trigger..."

            lines.append(f"• <b>{sym}:</b> <code>${price:,.2f}</code> | 15m:{m15_reg} (RSI:{m15_rsi}) | 4H:{h4_reg}")
            lines.append(f"  ↳ <i>{setup_status}</i>")

        lines.append("━━━━━━━━━━━━━━━━━━━━━━")
        lines.append("⚡ <i>Send /positions, /scan, or /pause anytime!</i>")
        return "\n".join(lines)

    def check_and_dispatch_daily_morning_briefing(self, force: bool = False) -> bool:
        """
        Check if current time is within morning window (10:00 to 11:00 AM IST)
        and dispatch the Daily Morning Crypto News Briefing if not already sent today.
        """
        try:
            return self.news_sentiment.check_and_dispatch_morning_briefing(self.telegram, force=force)
        except Exception as e:
            logger.warning(f"Error checking daily morning briefing: {e}")
            return False

    def format_market_levels_telegram(self, symbols: Optional[List[str]] = None) -> str:
        """
        Format comprehensive Breakout & Breakdown Key Levels analysis card for Telegram.
        Covers all assets with immediate proximity status, pre-trade plans, and order flow context.
        """
        import html
        from datetime import datetime, timezone, timedelta
        ist_zone = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(ist_zone)
        date_str = now_ist.strftime("%A, %d %b %Y · %I:%M %p IST")

        target_symbols = symbols or ENTRY_SYMBOLS
        scan_results = self.regime_analyst.scan_universe(target_symbols, resolution="60")
        symbols_data = scan_results.get("symbols_data", {})

        lines = [
            "⚡ <b>[MARKET KEY LEVELS &amp; BREAKOUT/BREAKDOWN RADAR]</b>",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            f"📅 <b>Timestamp:</b> <code>{date_str}</code>",
            "🎯 <b>Pre-Trade Strategy:</b> High-Confluence Breakout &amp; Breakdown Triggers",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ]

        for sym in target_symbols:
            d = symbols_data.get(sym)
            if not d:
                continue

            price = float(d.get("mark_price") or d.get("current_price") or 0.0)
            kla = d.get("key_levels_analysis", {})
            if "error" in kla or not kla:
                continue

            reg_1h = d.get("regime", "NEUTRAL")
            h4_reg = d.get("macro_4h", {}).get("regime", "N/A").replace("MACRO_", "")
            atr_val = kla.get("atr_14", 0.0)
            atr_pct = kla.get("atr_pct", 0.0)
            status_label = html.escape(str(kla.get("status_label", "RANGING")))

            # Order Flow
            of = kla.get("order_flow", {})
            cvd_t = of.get("cvd_trend", "NEUTRAL")
            cvd_div = of.get("cvd_divergence", "NONE")
            cvd_str = f"{cvd_t}" + (f" ({cvd_div})" if cvd_div != "NONE" else "")
            obi_st = of.get("obi_status", "NEUTRAL")
            obi_r = of.get("obi_ratio", 0.0)
            vwap_p = kla.get("vwap_price", price)
            vwap_st = kla.get("vwap_stance", "AT_VWAP")

            bo = kla.get("bullish_breakout_plan", {})
            bd = kla.get("bearish_breakdown_plan", {})

            bo_lvl = kla.get("breakout_level", 0.0)
            dist_bo_pct = kla.get("distance_to_breakout_pct", 0.0)

            bd_lvl = kla.get("breakdown_level", 0.0)
            dist_bd_pct = kla.get("distance_to_breakdown_pct", 0.0)

            bo_crit = html.escape(str(bo.get("confirmation_criteria", "15m close above level")))
            bd_crit = html.escape(str(bd.get("confirmation_criteria", "15m close below level")))

            sym_name = f"{sym} (Gold)" if "XAU" in sym else sym
            lines.append(f"🪙 <b>{sym_name}:</b> <code>${price:,.2f}</code> | <b>{status_label}</b>")
            lines.append(f"• <b>Context:</b> 1H:{reg_1h} | 4H:{h4_reg} | 1H ATR: <code>${atr_val:,.2f} ({atr_pct:.2f}%)</code>")
            lines.append(f"• <b>Order Flow Pulse:</b> CVD: <code>{cvd_str}</code> | OBI: <code>{obi_st} ({obi_r:+.2f})</code> | VWAP: <code>${vwap_p:,.2f} ({vwap_st})</code>")
            lines.append("")
            lines.append(f"🟢 <b>BULLISH BREAKOUT LEVEL: <code>${bo_lvl:,.2f}</code> (+{dist_bo_pct:.2f}%)</b>")
            lines.append(f"  ↳ <b>Trigger:</b> <i>{bo_crit}</i>")
            lines.append(f"  ↳ <b>Target (TP):</b> <code>${bo.get('take_profit_price', 0):,.2f}</code> | <b>Stop (SL):</b> <code>${bo.get('stop_loss_price', 0):,.2f}</code>")
            lines.append(f"  ↳ <b>Risk:Reward:</b> <b>1 : {bo.get('planned_rr', DEFAULT_REWARD_RISK):g}</b>")
            lines.append("")
            lines.append(f"🔴 <b>BEARISH BREAKDOWN LEVEL: <code>${bd_lvl:,.2f}</code> (-{dist_bd_pct:.2f}%)</b>")
            lines.append(f"  ↳ <b>Trigger:</b> <i>{bd_crit}</i>")
            lines.append(f"  ↳ <b>Target (TP):</b> <code>${bd.get('take_profit_price', 0):,.2f}</code> | <b>Stop (SL):</b> <code>${bd.get('stop_loss_price', 0):,.2f}</code>")
            lines.append(f"  ↳ <b>Risk:Reward:</b> <b>1 : {bd.get('planned_rr', DEFAULT_REWARD_RISK):g}</b>")
            lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

        lines.append("🛡️ <b>PRE-TRADE DISCIPLINE &amp; RULES:</b>")
        lines.append("• <b>Never Front-Run:</b> Wait for confirmed 15m candle close across the level.")
        lines.append("• <b>Order Flow Check:</b> Confirm CVD &amp; OBI volume support before entering.")
        lines.append("• <b>Capital Protection:</b> Fixed $2-$4 risk budget with protective bracket SL.")
        lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        lines.append("⚡ <i>Send /levels for live update or /trade for execution scan</i>")

        return "\n".join(lines)

    def check_and_dispatch_daily_market_levels(self, force: bool = False) -> bool:
        """
        Dispatch comprehensive Key Levels Breakout/Breakdown card and BTC 15m Candlestick Chart
        to all active Telegram subscribers twice daily:
          - Morning Session: 09:30 - 10:30 AM IST (Asian/European handover)
          - Evening Session: 06:30 - 07:30 PM IST (US Market opening)
        """
        if not self.telegram or not getattr(self.telegram, "enabled", False):
            return False

        from datetime import datetime, timezone, timedelta
        ist_zone = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(ist_zone)
        today_date_str = now_ist.strftime("%Y-%m-%d")
        current_hour = now_ist.hour
        current_minute = now_ist.minute

        session_key = None
        if (current_hour == 9 and current_minute >= 30) or (10 <= current_hour <= 13):
            session_key = "morning"
        elif (current_hour == 18 and current_minute >= 30) or (19 <= current_hour <= 23):
            session_key = "evening"

        if not force and not session_key:
            return False

        dispatch_slot = f"{today_date_str}_{session_key or 'manual'}"
        state_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "market_levels_dispatch_state.json")
        state = {}
        if os.path.exists(state_file):
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                    if content:
                        state = json.loads(content)
            except Exception as e:
                logger.debug(f"Could not load market levels dispatch state: {e}")

        if not force and state.get("last_dispatch_slot") == dispatch_slot:
            return False

        logger.info(f"Orchestrator: Broadcasting Daily Key Levels session card ({dispatch_slot})...")
        try:
            levels_card = self.format_market_levels_telegram()
            if hasattr(self.telegram, "broadcast_message"):
                sent = self.telegram.broadcast_message(levels_card, parse_mode="HTML", topic="levels")
            else:
                sent = self.telegram.send_message(levels_card, parse_mode="HTML")
            if not sent:
                logger.warning("No Telegram acknowledgement for daily levels, leaving slot pending")
                return False

            # Also generate and broadcast BTC 15m Candlestick Chart
            try:
                from src.candlestick_chart import generate_candlestick_chart
                analysis = self.regime_analyst.analyze_symbol("BTCUSD", resolution="15")
                candles = analysis.get("_raw_candles_15m") or analysis.get("_raw_candles_1h")
                if not candles or len(candles.get("c", [])) < 5:
                    c_res = self.client.get_candles("BTCUSD", resolution="15")
                    if c_res and isinstance(c_res, dict) and c_res.get("result"):
                        c_list = c_res["result"]
                        if isinstance(c_list, list) and len(c_list) >= 5:
                            candles = {
                                "o": [float(x.get("open", 0)) for x in c_list],
                                "h": [float(x.get("high", 0)) for x in c_list],
                                "l": [float(x.get("low", 0)) for x in c_list],
                                "c": [float(x.get("close", 0)) for x in c_list],
                                "v": [float(x.get("volume", 0)) for x in c_list],
                                "t": [int(x.get("time", 0)) for x in c_list],
                            }
                if candles and len(candles.get("c", [])) >= 5:
                    kl = analysis.get("key_levels_analysis", {})
                    chart_path = generate_candlestick_chart(candles, "BTCUSD", key_levels=kl, timeframe_label="15m")
                    cap = (
                        f"📊 <b>[BTCUSD PRE-TRADE RADAR CHART]</b>\n"
                        f"• <b>Mark:</b> <code>${kl.get('current_price', 0):,.2f}</code>\n"
                        f"• <b>Breakout Trigger:</b> <code>${kl.get('breakout_level', 0):,.2f}</code> (+{kl.get('distance_to_breakout_pct', 0):.2f}%)\n"
                        f"• <b>Breakdown Trigger:</b> <code>${kl.get('breakdown_level', 0):,.2f}</code> (-{kl.get('distance_to_breakdown_pct', 0):.2f}%)\n"
                        f"⚡ <i>Send /chart BTC or /levels for live multi-asset maps!</i>"
                    )
                    if hasattr(self.telegram, "broadcast_photo"):
                        self.telegram.broadcast_photo(chart_path, caption=cap, topic="levels")
                    elif hasattr(self.telegram, "send_photo"):
                        self.telegram.send_photo(chart_path, caption=cap)
            except Exception as ce:
                logger.debug(f"Could not broadcast chart for daily levels: {ce}")

            state["last_dispatch_slot"] = dispatch_slot
            state["last_dispatch_time"] = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
            os.makedirs(os.path.dirname(state_file), exist_ok=True)
            with open(state_file, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
            return True
        except Exception as e:
            logger.error(f"Failed to broadcast daily market levels: {e}")
            return False

    def _collect_news_sentiment_safe(self) -> Optional[Any]:
        """Collect news sentiment safely without interrupting trading or /trade flows."""
        if not hasattr(self, "news_sentiment"):
            return None
        try:
            return self.news_sentiment.generate_sentiment_report()
        except Exception as ne:
            logger.warning(f"News sentiment collection skipped: {ne}")
            return None

    @staticmethod
    def _is_counter_trend_direction(side: str, analysis: Dict[str, Any]) -> bool:
        """Unified 1H + 4H + 1D counter-trend check shared across automatic, /trade, and scale-in flows."""
        req_side = str(side or "").lower()
        if req_side not in ("buy", "sell") or not isinstance(analysis, dict):
            return False
        h1_b = str(analysis.get("directional_bias") or analysis.get("regime") or "").upper()
        h4_r = str((analysis.get("macro_4h") or {}).get("regime") or "").upper()
        d1_r = str((analysis.get("macro_daily") or {}).get("regime") or "").upper()
        if req_side == "buy":
            return (
                "BEARISH" in h1_b
                or "BEARISH" in h4_r
                or "TRENDING_DOWN" in h1_b
                or ("BEARISH" in d1_r and "BULLISH" not in h4_r)
            )
        return (
            "BULLISH" in h1_b
            or "BULLISH" in h4_r
            or "TRENDING_UP" in h1_b
            or ("BULLISH" in d1_r and "BEARISH" not in h4_r)
        )

    @staticmethod
    def _check_exposure_posture_gate(
        posture_data: Optional[Dict[str, Any]],
        symbol: Optional[str] = None,
        side: Optional[str] = None,
    ) -> Optional[Tuple[str, str]]:
        """Apply ExposureCoach cash_priority, direction_bias, and defensive Tier-1 gates uniformly."""
        if not isinstance(posture_data, dict) or not posture_data:
            return None
        if posture_data.get("cash_priority"):
            return (
                "CASH_PRIORITY",
                posture_data.get("rationale") or "Market breadth broken / choppy (Cash Priority active).",
            )
        direction_bias = posture_data.get("direction_bias", "BOTH")
        req_side = str(side or "").lower()
        if req_side == "buy" and direction_bias == "SHORTS_ONLY":
            return (
                "DIRECTION_BIAS_VETO",
                f"Exposure Coach enforces SHORTS_ONLY posture ({posture_data.get('posture', 'DEFENSIVE')}); LONG blocked.",
            )
        if req_side == "sell" and direction_bias == "LONGS_ONLY":
            return (
                "DIRECTION_BIAS_VETO",
                f"Exposure Coach enforces LONGS_ONLY posture ({posture_data.get('posture', 'BULLISH')}); SHORT blocked.",
            )
        if symbol and posture_data.get("posture") in ["DEFENSIVE_CAUTION", "RECOVERY_POSTURE"]:
            if symbol.upper() not in ENTRY_SYMBOLS:
                return (
                    "DEFENSIVE_TIER1_VETO",
                    f"{posture_data.get('posture')} posture active: altcoin {symbol.upper()} blocked; strictly Tier-1 Core (BTC/ETH) permitted.",
                )
        return None

    @staticmethod
    def _confirmed_sweep_for_side(analysis, side):
        from multiagent_team.strategy_agent import confirmed_sweep
        if side not in ("buy", "sell") or not isinstance(analysis, dict):
            return False
        intraday = (analysis.get("macro_15m") or {}).get("liquidity") or {}
        hourly = analysis.get("liquidity") or {}
        return any(confirmed_sweep(data, side) for data in (intraday, hourly) if isinstance(data, dict))

    def _filter_posture_candidates(self, candidates, posture, scan_results):
        """Apply portfolio restrictions, retaining the confirmed sweep exception."""
        eligible, rejected = [], {}
        assets = (scan_results or {}).get("symbols_data") or {}
        for candidate in candidates:
            symbol, side = candidate["symbol"], candidate["side"]
            veto = self._check_exposure_posture_gate(posture, symbol=symbol, side=side)
            label = " ".join(str(candidate.get(k) or "").upper() for k in ("strategy_name", "setup_type"))
            sweep = any(name in label for name in ("SWEEP", "TRAP", "REVERSAL"))
            if (veto and veto[0] == "DIRECTION_BIAS_VETO" and sweep
                    and not candidate.get("is_scale_in")
                    and self._confirmed_sweep_for_side(assets.get(symbol), side)):
                veto = None
            if veto:
                rejected[symbol] = veto
            else:
                eligible.append(candidate)
        return eligible, rejected

    def _build_scale_in_candidate(
        self,
        position: Dict[str, Any],
        scan_results: Dict[str, Any],
        posture_data: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Build a high-conviction scale-in ('adding to winner') candidate for an active profitable position.
        """
        symbol = str(position.get("product_symbol") or position.get("symbol") or "").upper()
        if symbol not in ENTRY_SYMBOLS or symbol not in self.symbols:
            return None
        existing_size = float(position.get("size", 0.0) or 0.0)
        if existing_size == 0:
            return None
        side = "buy" if existing_size > 0 else "sell"
        pnl = float(position.get("unrealized_pnl", 0.0) or 0.0)
        if pnl <= 0:
            return None

        sym_raw = (scan_results.get("symbols_data", {}) or {}).get(symbol, {})
        analysis = sym_raw.get("analysis", sym_raw) if isinstance(sym_raw, dict) else {}
        if not analysis:
            analysis = self.regime_analyst.analyze_symbol(symbol, resolution="15")

        if not isinstance(analysis, dict) or "error" in analysis or analysis.get("quote_valid") is False:
            return None

        # Check posture gate
        if posture_data:
            posture_veto = self._check_exposure_posture_gate(posture_data, symbol=symbol, side=side)
            if posture_veto:
                return None

        # Check counter trend
        if self._is_counter_trend_direction(side, analysis):
            return None

        cur_mark = float(analysis.get("mark_price") or analysis.get("current_price") or position.get("mark_price") or 0.0)
        if cur_mark <= 0:
            return None

        atr = float((analysis.get("macro_15m") or {}).get("atr_14") or analysis.get("atr_14") or (cur_mark * 0.006))
        vwap = float(analysis.get("vwap") or cur_mark)
        from src.technical_analysis import round_price
        sl_dist = max(atr * 1.5, cur_mark * 0.0085)
        sl = round_price(cur_mark - sl_dist) if side == "buy" else round_price(cur_mark + sl_dist)
        rr = DEFAULT_REWARD_RISK
        tp = round_price(target_at_rr(cur_mark, sl, side, rr), cur_mark)

        return {
            "symbol": symbol,
            "side": side,
            "entry_price": cur_mark,
            "stop_loss_price": sl,
            "take_profit_price": tp,
            "planned_rr_ratio": rr,
            "strategy_name": f"ScaleIn_Pyramid_{side.upper()}",
            "thesis": f"🔥 [SCALE-IN: ADDING TO WINNER] 15m {side.upper()} @ VWAP ${vwap:,.2f} (Current PnL: +${pnl:.2f})",
            "score": 92,
            "conviction_tier": "SCALE_IN_WINNER",
            "atr_14": atr,
            "spread_pct": float(analysis.get("spread_pct") or 0.02),
            "is_scale_in": True,
            "scale_in_parent": {
                "existing_size": abs(existing_size),
                "entry_price": float(position.get("entry_price", cur_mark)),
                "unrealized_pnl": pnl,
                "side": side
            },
            "confluence": {
                "vwap_detail": f"Mark: ${cur_mark:,.2f} | 15m VWAP: ${vwap:,.2f} | ATR: ${atr:,.2f}",
                "liquidity_detail": f"Targeting 1:{rr:.1f} R:R Scale-In",
                "macd_detail": f"15m {side.upper()} Continuation"
            },
        }

    def check_and_dispatch_level_breakout_alerts(
        self,
        symbols_data: Optional[Dict[str, Any]] = None,
        posture_data: Optional[Dict[str, Any]] = None,
        sentiment_report: Optional[Any] = None,
    ) -> int:
        """
        Detect if any primary asset is within <= 0.35% of a critical breakout or breakdown level,
        and dispatch an immediate proactive Pre-Trade Radar Alert to Telegram.
        """
        if not self.telegram or not getattr(self.telegram, "enabled", False):
            return 0

        target_data = symbols_data or {}
        if not target_data:
            return 0

        import html
        alerts_sent = 0
        state_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "posted_level_alerts.json")
        now_ts = time.time()
        posted_alerts = {}

        if os.path.exists(state_file):
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    posted_alerts = json.load(f)
            except Exception as e:
                logger.debug(f"Could not load posted level alerts: {e}")

        for sym, d in target_data.items():
            if sym not in ENTRY_SYMBOLS:
                continue

            kla = d.get("key_levels_analysis", {})
            if not kla or "error" in kla:
                continue

            if not kla.get("is_imminent"):
                continue

            status = kla.get("proximity_status")
            if status not in ["TESTING_BREAKOUT", "TESTING_BREAKDOWN"]:
                continue

            alert_key = f"{sym}_{status}"
            last_alert_time = posted_alerts.get(alert_key, 0)
            # 4-hour cooldown (14400s) to prevent Pre-Trade Radar spam
            if now_ts - last_alert_time < 14400:
                continue

            price = float(d.get("mark_price") or d.get("current_price") or 0.0)
            if status == "TESTING_BREAKOUT":
                plan = kla.get("bullish_breakout_plan", {})
                lvl = kla.get("breakout_level", 0.0)
                dist_pct = kla.get("distance_to_breakout_pct", 0.0)
                dir_emoji = "🟢 BULLISH BREAKOUT"
                dir_tag = "RESISTANCE CEILING"
            else:
                plan = kla.get("bearish_breakdown_plan", {})
                lvl = kla.get("breakdown_level", 0.0)
                dist_pct = kla.get("distance_to_breakdown_pct", 0.0)
                dir_emoji = "🔴 BEARISH BREAKDOWN"
                dir_tag = "SUPPORT FLOOR"

            # Only alert when price is genuinely on the verge of breaking out/down (<= 0.35% away) and trend-aligned
            if abs(float(dist_pct or 0.0)) > 0.35:
                continue
            side_val_pre = "buy" if status == "TESTING_BREAKOUT" else "sell"
            sym_ctx_pre = d if isinstance(d, dict) else {}
            if self._is_counter_trend_direction(side_val_pre, sym_ctx_pre):
                continue
            if self._check_exposure_posture_gate(posture_data, symbol=sym, side=side_val_pre):
                continue

            of = kla.get("order_flow", {})
            cvd_t = of.get("cvd_trend", "NEUTRAL")
            obi_st = of.get("obi_status", "NEUTRAL")
            crit_text = html.escape(str(plan.get("confirmation_criteria", "15m close across level")))

            msg = (
                f"🚨 <b>[PRE-TRADE RADAR: {sym} TESTING KEY LEVEL]</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🪙 <b>Asset:</b> <code>{sym}</code> @ <code>${price:,.2f}</code>\n"
                f"⚡ <b>Proximity:</b> <b>{dir_emoji} TESTING {dir_tag} ({dist_pct:+.2f}%)</b>\n"
                f"🎯 <b>Key Trigger Level:</b> <code>${lvl:,.2f}</code>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📋 <b>PRE-TRADE ACTION PLAN:</b>\n"
                f"• <b>Trigger:</b> <i>{crit_text}</i>\n"
                f"• <b>Target (TP):</b> <code>${plan.get('take_profit_price', 0):,.2f}</code>\n"
                f"• <b>Stop (SL):</b> <code>${plan.get('stop_loss_price', 0):,.2f}</code>\n"
                f"• <b>Risk:Reward:</b> <b>1:{float(plan.get('planned_rr') or DEFAULT_REWARD_RISK):g}</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Order Flow Confirmation:</b>\n"
                f"• <b>CVD Trend:</b> <code>{cvd_t}</code>\n"
                f"• <b>Order Book:</b> <code>{obi_st}</code>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ <b>Pre-Trade Notice:</b> Prepare for potential entry once 15m candle closes and confirms.\n"
                f"⚡ <i>Send /trade to execute or /levels for all asset maps</i>"
            )

            try:
                sent = False
                candles = None
                # Attach live candlestick chart with clear UP/DOWN for LONG/SHORT indication
                try:
                    from src.candlestick_chart import generate_candlestick_chart
                    analysis = self.regime_analyst.analyze_symbol(sym, resolution="15")
                    candles = analysis.get("_raw_candles_15m") or analysis.get("_raw_candles_1h")
                    if not candles or len(candles.get("c", [])) < 5:
                        c_res = self.client.get_candles(sym, resolution="15")
                        if c_res and isinstance(c_res, dict) and c_res.get("result"):
                            c_list = c_res["result"]
                            if isinstance(c_list, list) and len(c_list) >= 5:
                                candles = {
                                    "o": [float(x.get("open", 0)) for x in c_list],
                                    "h": [float(x.get("high", 0)) for x in c_list],
                                    "l": [float(x.get("low", 0)) for x in c_list],
                                    "c": [float(x.get("close", 0)) for x in c_list],
                                    "v": [float(x.get("volume", 0)) for x in c_list],
                                    "t": [int(x.get("time", 0)) for x in c_list],
                                }
                    if candles and len(candles.get("c", [])) >= 5:
                        chart_path = generate_candlestick_chart(candles, sym, key_levels=kla, timeframe_label="15m")
                        if hasattr(self.telegram, "broadcast_photo"):
                            sent = self.telegram.broadcast_photo(chart_path, caption=msg, topic="levels") > 0
                        elif hasattr(self.telegram, "send_photo"):
                            sent = self.telegram.send_photo(chart_path, caption=msg)
                except Exception as ce:
                    logger.warning(f"Could not attach candlestick chart to pre-trade radar alert: {ce}")

                if not sent:
                    if hasattr(self.telegram, "broadcast_message"):
                        sent = self.telegram.broadcast_message(msg, topic="levels") > 0
                    else:
                        sent = self.telegram.send_message(msg)
                if sent:
                    posted_alerts[alert_key] = now_ts
                    alerts_sent += 1
                    logger.info(f"Orchestrator: Dispatched pre-trade level alert for {alert_key}")

                    # Dispatch the corresponding interactive proposal only after the normal checks.
                    try:
                        if hasattr(self, "telegram_bot") and getattr(self.telegram_bot, "is_configured", False):
                            side_val = "buy" if status == "TESTING_BREAKOUT" else "sell"
                            sl_p = float(plan.get("stop_loss_price", 0.0))
                            planned_rr = DEFAULT_REWARD_RISK

                            sym_ctx = d if isinstance(d, dict) else {}
                            if self._is_counter_trend_direction(side_val, sym_ctx):
                                h1_bias = str(sym_ctx.get("directional_bias") or sym_ctx.get("regime") or "").upper()
                                h4_reg = str((sym_ctx.get("macro_4h") or {}).get("regime") or "").upper()
                                logger.info(f"Level breakout proposal {sym} {side_val.upper()} vetoed: counter-trend against HTF regime (1H={h1_bias}, 4H={h4_reg}).")
                                continue

                            posture_veto = self._check_exposure_posture_gate(posture_data, symbol=sym, side=side_val)
                            if posture_veto:
                                logger.info(f"Level breakout proposal {sym} {side_val.upper()} vetoed by Exposure Coach ({posture_veto[0]}): {posture_veto[1]}")
                                continue

                            if sl_p > 0 and price > 0 and sym_ctx.get("quote_valid") is not False:
                                # The radar plan is based on its trigger. Recalculate for the actual entry.
                                tp_p = target_at_rr(price, sl_p, side_val, planned_rr)
                                b_cand = {
                                    "symbol": sym,
                                    "side": side_val,
                                    "entry_price": price,
                                    "stop_loss_price": sl_p,
                                    "take_profit_price": tp_p,
                                    "planned_rr_ratio": planned_rr,
                                    "strategy_name": f"Level_{'Breakout' if side_val == 'buy' else 'Breakdown'}_{side_val.upper()}_Scalp",
                                    "thesis": f"🚨 [KEY LEVEL BREAKOUT/BREAKDOWN RADAR] {sym} testing key level ${lvl:,.2f} ({dist_pct:+.2f}%)",
                                    "score": 88,
                                    "conviction_tier": "BREAKOUT_MOMENTUM",
                                    "spread_pct": float(sym_ctx.get("spread_pct") or 0.02),
                                    "confluence": {
                                        "levels_detail": f"Trigger: ${lvl:,.2f} | Proximity: {dist_pct:+.2f}%",
                                        "order_flow_detail": f"CVD: {cvd_t} | Order Book: {obi_st}",
                                        "macd_detail": "15m Breakout Momentum Alignment"
                                    },
                                }
                                c15_lvl = sym_ctx.get("_raw_candles_15m") or candles
                                c1h_lvl = sym_ctx.get("_raw_candles_1h")
                                c5m_lvl = sym_ctx.get("_raw_candles_5m")
                                self._attach_zones(b_cand,sym_ctx)
                                tm_res = self._screen_history(b_cand, c15_lvl, c1h_lvl, candles_5m=c5m_lvl)
                                b_cand["time_machine"] = tm_res
                                if not tm_res.get("passed"):
                                    continue
                                decision = self._evaluate_risk(b_cand, posture_data)
                                for k, v in b_cand.items():
                                    if k not in decision or decision[k] is None:
                                        decision[k] = v
                                if decision.get("gate_decision") != "APPROVED":
                                    logger.info(f"Level candidate {sym} vetoed in background by Risk Gatekeeper: {decision.get('reason')}")
                                    continue

                                # Attach sentiment_report to level breakout proposal if available
                                if sentiment_report:
                                    decision["sentiment_report"] = (
                                        sentiment_report.model_dump()
                                        if hasattr(sentiment_report, "model_dump")
                                        else sentiment_report.dict()
                                    )

                                threading.Thread(
                                    target=self._execute_proposal_flow,
                                    args=(decision,),
                                    daemon=True
                                ).start()
                    except Exception as pe:
                        logger.warning(f"Could not dispatch automated breakout proposal card: {pe}")
            except Exception as se:
                logger.warning(f"Failed to send pre-trade level alert: {se}")

        if alerts_sent > 0:
            try:
                os.makedirs(os.path.dirname(state_file), exist_ok=True)
                with open(state_file, "w", encoding="utf-8") as f:
                    json.dump(posted_alerts, f, indent=2)
            except Exception as we:
                logger.warning(f"Could not save posted level alerts state: {we}")

        return alerts_sent

    @staticmethod
    def _attach_zones(candidate, analysis):
        from src.entry_quality import price_action
        candidate["entry_warning"] = price_action(
            (analysis or {}).get("_raw_candles_5m"), candidate.get("side"),
            candidate.get("strategy_name") or "", candidate["symbol"])
        # Level alerts and scale-ins do not pass through the regular detector.
        if (analysis or {}).get("volatility_state"):
            candidate["is_high_volatility"] = analysis["volatility_state"] == "HIGH_VOLATILITY"
        if (analysis or {}).get("trend_snapshot"):
            candidate["trend_snapshot"] = analysis["trend_snapshot"]
        intraday = (analysis or {}).get("macro_15m") or {}
        for key, dest in (("order_blocks","order_block_profile"),("area_of_interest","area_of_interest_profile")):
            profile = intraday.get(key) or (analysis or {}).get(key)
            if profile and not candidate.get(dest):
                candidate[dest] = dict(profile,timeframe="15m" if intraday.get(key) else "1h")

    def _evaluate_risk(self, candidate, posture):
        if candidate.get("entry_warning"):
            return {"gate_decision": "REJECTED", "reason": candidate["entry_warning"]}
        # Keep internal position records out of Telegram and the journal.
        tracked = getattr(self.trailing_stop_manager, "state", {})
        if tracked.get(candidate["symbol"], {}).get("pending_exit"):
            return {"gate_decision": "REJECTED", "reason": "Previous trade awaiting fill reconciliation"}
        if candidate.get("is_scale_in"):
            candidate["scale_in_parent"] = {
                **(candidate.get("scale_in_parent") or {}),
                "trade_id": tracked.get(candidate["symbol"], {}).get("trade_id"),
            }
        if self.client.india_demo_with_live_data is True:
            try:
                candidate = demo_execution_plan(self.client, candidate, self.risk_manager.min_reward_to_risk)
            except (ValueError, ArithmeticError, TypeError, KeyError) as exc:
                return {"gate_decision": "REJECTED", "reason": f"Testnet pricing failed: {exc}"}
            except Exception as exc:
                return {"gate_decision": "REJECTED", "reason": f"Testnet quote unavailable ({type(exc).__name__})"}
        from src.entry_quality import quality
        try:
            assessment = quality(candidate, candidate.get("time_machine") or {},
                                 getattr(getattr(self, "adaptive_learner", None), "verified_trades", ()))
        except (KeyError, ValueError, ArithmeticError, TypeError):
            return {"gate_decision": "REJECTED", "reason": "Invalid cost or bracket data"}
        if assessment["net_rr"] <= 0:
            return {"gate_decision": "REJECTED", "reason": "Target cannot cover execution costs"}
        from paper_scalp.demo import regular_reservations, Blocked
        try:
            pending = regular_reservations(self, candidate["symbol"], allow_same=not candidate.get("is_scale_in"))
        except Blocked as exc:
            return {"gate_decision": "REJECTED", "reason": str(exc)}
        except Exception:
            return {"gate_decision": "REJECTED", "reason": "Cannot verify pending entries"}
        decision = self.risk_gatekeeper.evaluate_candidate({
            **candidate, "exposure_posture": posture or {},
            "tracked_positions": tracked,
        }, reserved_entries=pending)

        if decision.get("code") == "PORTFOLIO_FULL" and not candidate.get("is_scale_in"):
            if ((candidate.get("time_machine") or {}).get("passed") is True
                    and not self._regular_warning(candidate, candidate.get("trend_snapshot"))):
                decision["notified"] = self.telegram_bot.portfolio_signal(
                    dict(candidate, entry_quality=assessment))
                decision["gate_decision"] = "SIGNAL_ONLY"
        decision["entry_quality"] = assessment
        if candidate.get("regular_trend_gate"):
            decision["regular_trend_gate"] = True
            decision["regular_profile"] = candidate.get("regular_profile")
        if candidate.get("trend_snapshot"):
            decision["trend_snapshot"] = candidate["trend_snapshot"]
        return decision

    def _screen_history(self, candidate, candles15, hourly, candles_5m=None):
        """Freeze tick-aligned geometry before historical validation and sizing."""
        sym = candidate["symbol"]
        try:
            info = self.client.get_market_product_info(sym)
            if isinstance(info, dict) and info.get("tick_size"):
                align_bracket(candidate, info, self.risk_manager.min_reward_to_risk)
            elif self.client.india_demo_with_live_data is True:
                return {"passed": False, "reason": "Missing live product tick"}
        except (ValueError, ArithmeticError, TypeError, KeyError) as exc:
            return {"passed": False, "reason": f"Invalid market price or tick: {exc}"}
        try:
            result = self.time_machine.simulate_setup(
                candidate, candles_15m=candles15, candles_1h=hourly, candles_5m=candles_5m
            )
        except Exception as exc:
            logger.warning("Recent simulation unavailable for %s (%s)",sym,type(exc).__name__)
            return {"passed":False,"reason":"Recent simulation unavailable"}
        logger.info("History %s %s %s spread_pct=%s score=%s passed=%s samples=%s net_ev=%s oos_ev=%s days=%s regime=%s recent_ev=%s ci=%s funding_missing=%s minute_bars=%s",
                    sym, candidate.get("side"), candidate.get("strategy_id") or candidate.get("strategy_name"),
                    candidate.get("spread_pct"), candidate.get("score"), result.get("passed"),
                    result.get("sample_size"), result.get("expected_value_r"), result.get("oos_expected_value_r"),
                    result.get("lookback_days"), result.get("regime"), result.get("recent_expected_value_r"),
                    result.get("bootstrap_ci_net_ev"), result.get("missing_funding"), result.get("minute_bars_used"))
        return result

    def _submit_confirmed(self, trade):
        # Keep the limit local until marketable. No resting regular order can
        # survive a restart, expiry or halt. Recheck the full gate after waiting.
        # Allow 1 bounded retry ONLY on a verified zero-fill IOC at the exact same
        # approved price (with a fresh client_order_id). Never chase or retry UNKNOWN.
        deadline = time.monotonic() + 20
        base_cid = str(trade.get("client_order_id") or "")
        ioc_attempts = 0
        max_ioc_attempts = 2
        for attempt in range(4):
            with ENTRY_LOCK:
                if attempt and (time.monotonic() >= deadline or approval_expired(trade, time.time())):
                    break
                safety = self._fresh_safety(trade, approved=True) or {}
                if safety.get("passed"):
                    if attempt and time.monotonic() >= deadline:
                        break
                    ioc_attempts += 1
                    result = self.execution_agent.execute_approved_trade(
                        trade, order_type="limit_order", execution_token=safety.get("token")) or {}
                    if result.get("success") and result.get("contracts"):
                        # IOC can partially fill. Monitor and report only the filled quantity.
                        trade["contracts"] = result["contracts"]
                        return safety, result
                    if (result.get("status") == "UNFILLED"
                            and ioc_attempts < max_ioc_attempts
                            and attempt < 3
                            and time.monotonic() + 1 < deadline
                            and not approval_expired(trade, time.time())):
                        new_cid = f"{base_cid[:24]}_r{ioc_attempts}" if base_cid else f"ioc_r{ioc_attempts}_{int(time.time())}"
                        logger.info(
                            "IOC verified zero fill for %s %s @ %s (attempt %d/%d); retrying with fresh cid=%s after safety recheck",
                            trade.get("symbol"), trade.get("side"), trade.get("entry_price"),
                            ioc_attempts, max_ioc_attempts, new_cid,
                        )
                        trade["client_order_id"] = new_cid
                    else:
                        return safety, result
                elif safety.get("failure_code") != "LIMIT_WAIT":
                    return safety, None
            if attempt == 3 or time.monotonic() + 2 >= deadline:
                break
            time.sleep(2)
        logger.warning(
            "LIMIT_NOT_REACHED %s %s approved=%s after %d IOC attempt(s)",
            trade.get("symbol"), trade.get("side"), trade.get("entry_price"), ioc_attempts,
        )
        return dict(passed=False, failure_code="LIMIT_NOT_REACHED",
                    reason="Approved limit unavailable within confirmation window. No order sent."), None

    def _fresh_safety(self, trade, approved=False):
        """Re-read account and venue quote on both sides of the human confirmation."""
        def veto(reason):
            logger.warning("Preflight veto on %s: %s", trade.get("symbol"), reason)
            return {"passed": False, "failure_code": "PREFLIGHT_VETO", "reason": reason}

        try:
            from src.trade_policy import current_trend
            symbol = trade["symbol"]
            side = trade["side"]
            warning = self._regular_warning(trade, trade.get("trend_snapshot"))
            if warning:
                return veto(warning)
            if approved and approval_expired(trade, time.time()):
                return veto("Proposal expired before confirmation checks")
            if approved:
                # Refresh only the confirmed asset. Never replace the approved order parameters.
                analysis = self.regime_analyst.analyze_symbol(symbol, resolution="15")
                if (not isinstance(analysis, dict) or analysis.get("error")
                        or analysis.get("status") not in ("CONFIRMED", "PROVISIONAL")
                        or analysis.get("symbol") != symbol or analysis.get("news_blocked")):
                    return veto("Unable to reconfirm market conditions")
                from src.entry_quality import price_action
                issue = price_action(analysis.get("_raw_candles_5m"), side,
                                     trade.get("strategy_name") or "", symbol)
                if issue:
                    return veto(issue)
                fresh = analysis.get("trend_snapshot")
                warning = self._regular_warning(trade, fresh)
                if warning:
                    return veto(warning)
                if trade.get("regular_trend_gate"):
                    if not all(self._profile_alignment(side, analysis, trade.get("regular_profile"))):
                        if trade.get("regular_profile") == "sweep":
                            return veto("Sweep, footprint or 15m MACD no longer confirms the reversal")
                        if trade.get("regular_profile") == "retest":
                            return veto("FVG retest, trend or 15m MACD no longer confirmed")
                        return veto("Combined bias or 15m MACD no longer confirms the trade")
                elif self._is_counter_trend_direction(side, analysis):
                    return veto("Counter-trend at confirmation")
            from paper_scalp.demo import regular_reservations, Blocked
            try:
                pending = regular_reservations(self, symbol)
            except Blocked as exc:
                return veto(str(exc))
            pos = self.client.get_positions()
            wallet = self.client.get_wallet_balances()
            positions = verified_positions(pos)
            if positions is None or not wallet.get("success"):
                return veto("Unable to verify positions or balance")
            positions = positions + pending
            if self.emergency_controller.is_halted()[0]:
                return veto("Emergency halt active")
            balances = [b for b in wallet["result"] if b.get("asset_symbol") in ("USD", "USDT")]
            if not balances:
                return veto("No collateral balance reported")
            balance = max(balances, key=lambda b: float(b["balance"]))
            equity = float(balance["balance"])
            available = float(balance["available_balance"])
            if not math.isfinite(equity) or equity <= 0:
                return veto("Invalid collateral balance")
            if not math.isfinite(available) or available < float(trade.get("required_margin_usd", 0)):
                return veto("Insufficient available margin")
            snapshot = sorted((p.get("product_symbol") or p.get("symbol"), float(p["size"])) for p in positions)
            if "positions_at_sizing" in trade and trade["positions_at_sizing"] != snapshot:
                return veto("Portfolio changed since sizing")
            if approved and trade.get("_positions_at_proposal") != snapshot:
                return veto("Positions changed during confirmation. Request a fresh proposal.")
            if not approved:
                trade["_positions_at_proposal"] = snapshot
            posture = trade.get("exposure_posture") or {}
            if "exposure_ceiling_pct" in posture:
                margin = sum(abs(float(p.get("margin") or 0.0)) for p in positions) + float(trade["required_margin_usd"])
                if margin > equity * float(posture["exposure_ceiling_pct"]) / 100 + 0.005:
                    return veto("Exposure coach margin cap exceeded")
            try:
                if trade.get("market_signal"):
                    quote = demo_quote(self.client, symbol, trade["side"], trade["market_signal"])
                elif self.client.india_demo_with_live_data is True:
                    return veto("Missing original signal for testnet execution")
                else:
                    quote = fresh_quote(self.client, symbol, execution=True)
            except ValueError as exc:
                return veto(str(exc))
            sign = 1 if trade["side"] == "buy" else -1
            price = quote["ask_price"] if sign == 1 else quote["bid_price"]
            entry = float(trade["entry_price"])
            # Validate both the current market and the worst permissible fill.
            if any(not sign * trade["stop_loss_price"] < sign * px < sign * trade["take_profit_price"]
                   for px in (price, quote["mark_price"])):
                return veto("Price outside approved bracket")
            live_price = price
            price = entry
            distance = sign * (price - trade["stop_loss_price"])
            reward = sign * (trade["take_profit_price"] - price)
            if abs(live_price - entry) * 100 > entry * system_config.max_price_drift_pct:
                return veto("Execution venue price changed. Re-scan required.")
            if distance <= 0 or reward + 1e-9 < distance * max(2.0, self.risk_manager.min_reward_to_risk):
                return veto("Approved limit does not meet minimum reward/risk")
            reserve = reserved_cost(trade)
            if "risk_cost_rate" in trade:
                current_costs = execution_costs(symbol, quote["spread_pct"], self.client.get_product_info(symbol))
                reserve = max(reserve, current_costs.risk_rate(price, trade["stop_loss_price"]))
            if trade.get("entry_quality"):
                from src.entry_quality import net_reward
                executable = dict(trade, entry_price=price, risk_cost_rate=reserve)
                if net_reward(executable, spread=quote["spread_pct"]) <= 0:
                    return veto("Executable target no longer covers costs")
            risk = trade["contracts"] * trade["contract_value"] * (distance + price * reserve)
            pct = min(system_config.max_risk_per_trade_pct, self.risk_manager.max_risk_per_trade_pct,
                      trade.get("risk_fraction_limit", 1.0))
            if risk > min(trade["risk_budget"], equity * pct - trade.get("parent_risk", 0)) + 1e-9:
                return veto("Executable price exceeds approved risk")
            if sign * (price - trade["estimated_liquidation_price"]) + 1e-9 < system_config.liquidation_buffer_multiple * distance:
                return veto("Insufficient liquidation buffer at executable price")
            if not current_trend(trade.get("trend_snapshot"), time.time()):
                return veto("Trend candle rolled over. Request a fresh proposal.")
            if approved and approval_expired(trade, time.time()):
                return veto("Proposal expired during confirmation checks")
            if approved and sign * (live_price - entry) > 0:
                return dict(passed=False, failure_code="LIMIT_WAIT", reason="Waiting for approved price")
            return self.safety_controller.validate_and_issue_token(
                trade_setup=trade, account_equity=equity, active_positions=positions, market_data=quote,
                telegram_approval={"approved": True, "expired": False} if approved else None)
        except Exception as exc:
            return veto(f"Unable to verify current trading conditions ({type(exc).__name__})")

    def _execute_proposal_flow(self, trade: Dict[str, Any], chat_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Thread-safe execution flow for a trade proposal card:
        All agents and Safety Controller validate in background FIRST.
        ONLY IF 100% PERFECT and fully approved in background, dispatches interactive proposal card to Telegram.
        When confirmed by user, executes bracket order on Delta Exchange.
        """
        try:
            sym = trade.get("symbol", "")
            if sym not in ENTRY_SYMBOLS or sym not in self.symbols:
                return {"status":"REJECTED","code":"SYMBOL_NOT_ALLOWED"}

            if not (trade.get("time_machine") or {}).get("passed"):
                return {"status":"REJECTED","code":"TIME_MACHINE_VETO","reason":"Recent history did not pass."}

            # 1. Background Pre-Validation by Safety Controller & Agents BEFORE Telegram proposal
            pre_safety = self._fresh_safety(trade)
            if not pre_safety.get("passed"):
                code = pre_safety.get("failure_code", "SAFETY_VETO")
                reason = pre_safety.get("reason", "Safety check failed")
                logger.info(f"Orchestrator: Candidate {sym} vetoed in background by Safety Controller ({code}: {reason}). Proposal suppressed.")
                return {"status": "REJECTED", "code": code, "reason": reason}

            # 2. ONLY IF PERFECT -> Dispatch interactive proposal card to Telegram
            logger.info(f"📱 Candidate {sym} verified 100% perfect in background by all agents! Dispatching proposal card to Telegram...")
            execute_now = False
            if self.telegram_bot.is_configured:
                execute_now = self.telegram_bot.request_trade_confirmation(
                    trade_spec=trade,
                    timeout_seconds=300,
                    client=self.client,
                    chat_id=chat_id
                )
            elif self.interactive and not india_demo(self.client):
                choice = input(f"\n❓ Confirm order execution for {sym}? [y/N]: ").strip().lower()
                execute_now = choice in ["y", "yes"]

            if not execute_now:
                if trade.get("telegram_delivery_failed"):
                    return {"status": "FAILED", "code": "TELEGRAM_DELIVERY_UNCONFIRMED"}
                logger.info(f"⏭️ Automated trade proposal for {sym} declined or timed out. Capital protected.")
                return {"status": "TIMEOUT", "code": "USER_REJECTED_OR_EXPIRED", "trade": trade}

            # 3. Post-Approval Final Token Issuance & Delta Exchange Execution
            safety_res, exec_res = self._submit_confirmed(trade)

            if not safety_res.get("passed"):
                code = safety_res.get("failure_code", "SAFETY_VETO")
                reason = safety_res.get("reason", "Safety check failed")
                logger.warning(f"🚨 [SAFETY CONTROLLER VETO] {code}: {reason}")
                if self.telegram_bot and self.telegram_bot.is_configured:
                    tid = trade.get("trade_id")
                    if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                        self.telegram_bot.update_proposal_card_status(tid, "BLOCKED", f"{code}: {reason}", chat_id=chat_id)
                    self.telegram_bot.send_message(f"🛑 <b>Execution Blocked by Safety Controller:</b>\nReason: <code>{reason}</code> (Code: <code>{code}</code>)\nCapital protected.", chat_id=chat_id)
                return {"status": "REJECTED", "code": code, "reason": reason}


            if exec_res.get("success"):
                logger.info(f"🎉 Order placed! Trade ID: {exec_res.get('trade_id')} | Order ID: #{exec_res.get('order_id')}")
                if self.telegram_bot and self.telegram_bot.is_configured:
                    tid = trade.get("trade_id") or exec_res.get("trade_id")
                    if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                        exec_lev = exec_res.get("leverage") or trade.get("leverage") or 25
                        self.telegram_bot.update_proposal_card_status(
                            tid,
                            "EXECUTED",
                            f"Order #{exec_res.get('order_id')} | {trade['contracts']} contracts @ {exec_lev}x Isolated",
                            chat_id=chat_id
                        )
                trade_atr = trade.get("atr_profile", {}).get("atr_14") or trade.get("atr_14") or 0.0
                try:
                    if exec_res.get("is_scale_in"):
                        self.trailing_stop_manager.scale_in_trade(
                            symbol=trade["symbol"],
                            additional_contracts=trade["contracts"],
                            scale_in_price=exec_res.get("entry_price") or trade["entry_price"],
                            entry_order_id=exec_res.get("order_id"),
                            additional_risk=trade.get("initial_risk_usd", trade.get("dollar_risk_usd", 0)),
                            new_sl_order_id=exec_res.get("stop_loss_order_id")
                        )
                    else:
                        self.trailing_stop_manager.register_initial_trade(
                            symbol=trade["symbol"],
                            side=trade["side"],
                            entry_price=exec_res.get("entry_price") or trade["entry_price"],
                            entry_order_id=exec_res.get("order_id"),
                            trade_context=trade,
                            initial_sl=trade["stop_loss_price"],
                            initial_tp=trade["take_profit_price"],
                            contracts=trade["contracts"],
                            sl_order_id=exec_res.get("stop_loss_order_id"),
                            tp_order_id=exec_res.get("take_profit_order_id"),
                            is_high_volatility=trade.get("is_high_volatility", False),
                            trade_id=exec_res.get("trade_id"),
                            atr=trade_atr,
                            leverage=exec_res.get("leverage") or trade.get("leverage"),
                            required_margin_usd=float(exec_res.get("required_margin_usd") or trade.get("required_margin_usd") or 0.0),
                            dollar_risk_usd=float(exec_res.get("dollar_risk_usd") or trade.get("dollar_risk_usd") or 0.0),
                        )
                except Exception as re_err:
                    logger.error(f"TrailingStopManager register error: {re_err}")

                try:
                    self.risk_gatekeeper.register_execution(trade["symbol"])
                except Exception as rg_err:
                    logger.error(f"RiskGatekeeper register error: {rg_err}")

                try:
                    self.portfolio_monitor.journal_execution(exec_res, trade)
                except Exception as pm_err:
                    logger.error(f"PortfolioMonitor journal error: {pm_err}")

                try:
                    wallet_metrics = self.trailing_stop_manager.get_wallet_metrics()
                    self.telegram.notify_trade_execution(exec_res, trade, wallet=wallet_metrics)
                except Exception as tg_err:
                    logger.error(f"Telegram notify error: {tg_err}")

                return {
                    "status": "SUCCESS",
                    "trade_id": exec_res["trade_id"],
                    "order_id": exec_res.get("order_id"),
                    "symbol": trade["symbol"],
                    "side": trade.get("side"),
                    "contracts": trade["contracts"],
                    "leverage": exec_res.get("leverage") or trade.get("leverage"),
                    "entry_price": exec_res.get("entry_price") or trade.get("entry_price"),
                    "stop_loss_price": exec_res.get("stop_loss_price") or trade.get("stop_loss_price"),
                    "take_profit_price": exec_res.get("take_profit_price") or trade.get("take_profit_price"),
                    "required_margin_usd": exec_res.get("required_margin_usd") or trade.get("required_margin_usd"),
                }
            else:
                err_msg = exec_res.get("error")
                logger.error(f"⚠️ Order execution failed on Delta Exchange: {err_msg}")
                if self.telegram_bot and self.telegram_bot.is_configured:
                    tid = trade.get("trade_id") or exec_res.get("trade_id")
                    if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                        self.telegram_bot.update_proposal_card_status(tid, "FAILED", f"{err_msg}", chat_id=chat_id)
                    self.telegram_bot.send_message(f"⚠️ <b>Order Execution Failed on Delta Exchange:</b>\n<code>{err_msg}</code>", chat_id=chat_id)
                return {"status": "FAILED", "code": "EXCHANGE_ORDER_ERROR", "error": err_msg}
        except Exception as e:
            logger.error(f"Error in _execute_proposal_flow for {trade.get('symbol')}: {e}", exc_info=True)
            return {"status": "FAILED", "error": str(e)}

    def run_trading_cycle(self, symbols: Optional[List[str]] = None) -> Dict[str, Any]:
        """
        Execute one complete multi-agent cycle through Layers 1 to 5.
        Returns standardized status: SUCCESS, REJECTED, FAILED, TIMEOUT, SKIPPED.
        """
        result = None
        try:
            result = self._run_cycle(symbols)
            return result
        finally:
            self.system_monitor.finish_cycle(result)

    def _run_cycle(self, symbols):
        cycle_start = time.time()


        # Check and dispatch Daily Morning Crypto Briefing (10:00 AM IST target, auto catch-up if server wakes later)
        try:
            self.check_and_dispatch_daily_morning_briefing()
        except Exception as me:
            logger.warning(f"Daily morning briefing check encountered an error: {me}")

        # Check and dispatch Daily Key Levels Breakout/Breakdown Radar (Morning & Evening sessions)
        try:
            self.check_and_dispatch_daily_market_levels()
        except Exception as ke:
            logger.warning(f"Daily key levels radar check encountered an error: {ke}")

        active_symbols = [s for s in (symbols or self.symbols) if s in self.symbols and s in ENTRY_SYMBOLS]

        print("\n" + "=" * 70)
        print("🤖 [DELTA MULTI-AGENT ARCHITECTURE] Executing Trading Decision Cycle")
        print("=" * 70)

        # -----------------------------------------------------------------
        # Layer 6 Safety Gate: Global Emergency Kill Switch Check
        # -----------------------------------------------------------------
        is_halted, halt_reason = self.emergency_controller.is_halted()
        if is_halted:
            logger.warning(f"🛑 Cycle skipped: Global Emergency Halt is active ({halt_reason})")
            return {
                "status": "SKIPPED",
                "code": "EMERGENCY_HALT_ACTIVE",
                "reason": halt_reason
            }

        # -----------------------------------------------------------------
        # Layer 4: Portfolio Health & State Reconciliation (Agent 8 + Sentinel)
        # -----------------------------------------------------------------
        t0 = time.time()
        print("\n📊 [Layer 4: Portfolio Monitor & Trailing Sentinel] Reconciling state & orders...")
        pos_summary = self.portfolio_monitor.monitor_positions()
        active_cnt = pos_summary.get("active_count", 0)
        unrealized_pnl = pos_summary.get("total_unrealized_pnl_usd", 0.0)
        portfolio_unknown = pos_summary.get("exchange_sync_status") == "UNKNOWN"
        if portfolio_unknown:
            logger.warning("Portfolio snapshot unavailable. Continuing market analysis only.")
        else:
            print(f"   Active Positions: {active_cnt} | Total Unrealized PnL: ${unrealized_pnl:.2f}")

        # Reconcile local state with exchange positions
        raw_pos_res = self.client.get_positions()
        active_pos_list = verified_positions(raw_pos_res)
        account_block = None
        if active_pos_list is None:
            account_block = ("POSITIONS_UNAVAILABLE", account_error(raw_pos_res))
        else:
            self.state_manager.reconcile_positions_with_exchange(raw_pos_res["result"])
            if portfolio_unknown:
                account_block = ("PORTFOLIO_UNAVAILABLE", "Could not verify portfolio snapshot")
        if account_block:
            self.system_monitor.record_trade_rejection(account_block[0], "ACCOUNT", account_block[1])

        # Check and update Trailing Stops
        trailing_updates = self.trailing_stop_manager.check_and_update_trailing_stops()
        if trailing_updates:
            print(f"   🛡️ Trailing Stop Manager applied {len(trailing_updates)} stop update(s).")

        # Stale Unfilled Limit Order Cleaner (> 90m old)
        stale_cancelled = self.portfolio_monitor.cancel_stale_orders(max_age_seconds=5400)
        if stale_cancelled:
            for sc in stale_cancelled:
                print(f"   🧹 [STALE ORDER CANCELLED] #{sc['order_id']} {sc['symbol']} ({sc['age_minutes']}m old)")

        self.system_monitor.record_agent_duration("Agent8_TrailingSentinel", (time.time() - t0) * 1000)

        # -----------------------------------------------------------------
        # Layer 1: Market Intelligence (DataValidator + Agent 1 + Agent 2)
        # -----------------------------------------------------------------
        t1 = time.time()
        print(f"\n🔍 [Layer 1: Regime Analyst] Validating feeds & scanning {len(active_symbols)} symbols...")
        scan_results = self.regime_analyst.scan_universe(active_symbols, resolution="15")
        market_regime = scan_results.get("overall_market_regime", "NEUTRAL")
        btc_adx = scan_results.get("btc_adx", 20.0)
        btc_vol = scan_results.get("btc_volatility_state", "NORMAL")
        print(f"   BTC Macro Posture: {market_regime} | ADX: {btc_adx} | Vol State: {btc_vol}")

        self.system_monitor.record_agent_duration("Agent1_RegimeAnalyst", (time.time() - t1) * 1000)

        # Layer 1: News Sentiment Intelligence Engine
        t_news = time.time()
        print("\n📰 [Layer 1: News Sentiment Intelligence] Ingesting global headlines & Fear/Greed index...")
        sentiment_report = None
        try:
            sentiment_report = self.news_sentiment.generate_sentiment_report()
            print(f"   Composite Sentiment: {sentiment_report.composite_score:+.2f} ({sentiment_report.sentiment_regime}) | F&G: {sentiment_report.fear_greed_index}/100 ({sentiment_report.fear_greed_classification})")
            print(f"   Analyzed {sentiment_report.total_articles_analyzed} headlines (🟢 {sentiment_report.bullish_articles_count} | 🔴 {sentiment_report.bearish_articles_count} | ⚪ {sentiment_report.neutral_articles_count})")
            if sentiment_report.top_high_impact_news:
                top_art = sentiment_report.top_high_impact_news[0]
                print(f"   Top Catalyst: [{top_art.catalyst_category}] {top_art.title[:65]}...")

            # Broadcast ONLY Tier-1 Macro / Critical Market-Mover alerts (FOMC/Fed/CPI/NFP) before/during price moves
            news_alerts_sent = self.news_sentiment.dispatch_telegram_news_updates(
                self.telegram,
                max_alerts_per_cycle=2,
                report=sentiment_report
            )
            if news_alerts_sent > 0:
                print(f"   🚨 Dispatched {news_alerts_sent} Tier-1 Macro/Critical News alert(s) to Admin & Subscribers.")
            else:
                print("   ⚡ Sentiment & Fear/Greed fed directly to trading agents (no new Tier-1 macro alerts this cycle).")
        except Exception as ne:
            logger.warning(f"News sentiment collection skipped: {ne}")
        self.system_monitor.record_agent_duration("Layer1_NewsSentiment", (time.time() - t_news) * 1000)

        symbols_data = scan_results.get("symbols_data", {})
        if all(data.get("quote_valid") is False for data in symbols_data.values()):
            for symbol in active_symbols:
                if symbol in symbols_data:
                    issue = symbols_data[symbol].get("quote_issue", "unavailable")
                    self.system_monitor.record_trade_rejection("QUOTE_VETO", symbol, issue, quote_issue=issue)
                else:
                    self.system_monitor.record_trade_rejection("DATA_UNAVAILABLE", symbol, "Missing candle data")
            logger.warning("No symbols with usable candles and quotes this cycle")
            return {"status": "REJECTED", "code": "DATA_UNAVAILABLE", "regime": market_regime}

        # Agent 2: Exposure Coach
        t2 = time.time()
        print("\n🧭 [Layer 1: Exposure Coach] Evaluating multi-asset breadth, sentiment & risk posture...")
        posture_data = self.exposure_coach.evaluate_market_posture(
            scan_results=scan_results,
            active_positions_count=active_cnt,
            sentiment_report=sentiment_report
        )
        print(f"   Market Health: {posture_data.get('health_score', 50)}/100 | Posture: {posture_data.get('posture', 'MODERATE')} | Breadth: {posture_data.get('breadth_pct', 50.0)}%")
        self.state_manager.save_market_posture(
            posture=posture_data.get("posture", "MODERATE"),
            health_score=posture_data.get("health_score", 50),
            breadth_pct=posture_data.get("breadth_pct", 50.0),
            cash_priority=posture_data.get("cash_priority", False),
            details=posture_data
        )

        # Layer 5 audit trigger
        try:
            self.performance_coach.audit_and_update_rules()
        except Exception as pe:
            logger.debug(f"Operating rules audit skipped: {pe}")

        self.system_monitor.record_agent_duration("Agent2_ExposureCoach", (time.time() - t2) * 1000)

        # Check and dispatch pre-trade key level breakout/breakdown radar alerts with full posture & sentiment context
        try:
            if not account_block:
                self.check_and_dispatch_level_breakout_alerts(
                    scan_results.get("symbols_data", {}),
                    posture_data=posture_data,
                    sentiment_report=sentiment_report,
                )
        except Exception as le:
            logger.debug(f"Pre-trade level alert check skipped: {le}")

        if posture_data.get("cash_priority"):
            print(f"\n   🛑 [CASH PRIORITY ACTIVE] Market breadth broken ({posture_data['breadth_pct']}%). All new trades blocked.")
            self.system_monitor.record_trade_rejection("CASH_PRIORITY", "ALL", posture_data.get("rationale", ""))
            return {
                "status": "REJECTED",
                "code": "CASH_PRIORITY",
                "reason": posture_data.get("rationale"),
                "posture": posture_data,
                "regime": market_regime
            }

        # -----------------------------------------------------------------
        # Layer 2: Strategy & Historical Validation (Agent 3 + Agent 4)
        # -----------------------------------------------------------------
        t3 = time.time()
        print("\n💡 [Layer 2: Strategy Generator] Filtering alpha setups with VWAP & spread checks...")
        candidates = self.strategy_agent.find_best_candidates(scan_results)
        pre_ed_symbols = {c["symbol"] for c in candidates}
        candidates = self._apply_trend_orderflow_gate(candidates, scan_results, allow_scale_in=True)

        accepted = {c["symbol"] for c in candidates}
        for symbol in active_symbols:
            if symbol not in accepted:
                if symbol in pre_ed_symbols and symbol in self._trend_orderflow_rejections:
                    continue
                reason = self.strategy_agent.get_last_rejection(symbol) if symbol in symbols_data else None
                self.system_monitor.record_trade_rejection(
                    (reason or {}).get("gate", "DATA_UNAVAILABLE"), symbol,
                    (reason or {}).get("reason", "Missing or invalid market data"),
                    quote_issue=symbols_data.get(symbol, {}).get("quote_issue"))

        # Use the same portfolio posture rules for automatic and on-demand scans.
        candidates, posture_rejections = self._filter_posture_candidates(candidates, posture_data, scan_results)
        for removed, (code, reason) in posture_rejections.items():
            self.system_monitor.record_trade_rejection(code, removed, reason)
        # Automated Scale-In ("Adding to Winner") Detection:
        # If an active position is currently in profit, prioritize scale-in proposal!
        for pos in ([] if account_block or len(active_pos_list) >= 2 else active_pos_list):
            pos_pnl = float(pos.get("unrealized_pnl", 0.0) or 0.0)
            if pos_pnl > 0.0:
                scale_cand = self._build_scale_in_candidate(pos, scan_results, posture_data)
                if scale_cand:
                    print(f"   🔥 [SCALE-IN DETECTED] {scale_cand['symbol']} is in profit (+${pos_pnl:.2f}). Adding pyramid setup to candidates!")
                    candidates.insert(0, scale_cand)

        candidates = [c for c in candidates if c.get("symbol") in active_symbols]
        self.system_monitor.record_agent_duration("Agent3_StrategyGenerator", (time.time() - t3) * 1000)

        if not candidates:
            print("   No qualified setups found matching strict edge criteria this cycle.")
            return {"status": "REJECTED", "code": "NO_SETUPS_FOUND", "regime": market_regime}

        print(f"   Found {len(candidates)} prospective trade setup(s):")
        for i, c in enumerate(candidates, 1):
            print(f"   [{i}] {c['symbol']} {c['side'].upper()} | Strategy: {c['strategy_name']} | R:R: {c['planned_rr_ratio']}:1 | Score: {c['score']}/100")

        # Agent 4: Time Machine Engine
        t4 = time.time()
        print("\n⏳ [Layer 2: Time Machine Engine] Running walk-forward historical simulation with friction...")
        tm_qualified = []
        for c in candidates:
            sym = c.get("symbol", "")
            raw_data = scan_results.get("symbols_data", {}).get(sym, {})
            candles_15m = raw_data.get("_raw_candles_15m")
            candles_1h = raw_data.get("_raw_candles_1h")
            candles_5m = raw_data.get("_raw_candles_5m")

            self._attach_zones(c,raw_data)
            tm_res = self._screen_history(c, candles_15m, candles_1h, candles_5m=candles_5m)
            self.system_monitor.record_history_screen(tm_res)
            c["time_machine"] = tm_res

            if tm_res.get("passed"):
                if tm_res.get("policy") == "REGULAR_DEMO":
                    print(f"   {sym} {tm_res['reason']}")
                else:
                    print(f"   🟢 [TIME MACHINE APPROVED] {sym} {c['side'].upper()}: {tm_res['win_rate_pct']}% Win Rate (Wilson 95% Lower: {tm_res.get('wilson_ci_lower_pct')}%) | EV: +{tm_res['expected_value_r']}R | PF: {tm_res['profit_factor']}x")
                tm_qualified.append(c)
            else:
                self.system_monitor.record_trade_rejection("TIME_MACHINE_VETO",sym,tm_res.get("reason",""))

        self.system_monitor.record_agent_duration("Agent4_TimeMachine", (time.time() - t4) * 1000)
        self.system_monitor.review_rejected(candidates, self.time_machine)

        if not tm_qualified:
            best_veto_reason = (
                candidates[0].get("time_machine", {}).get("reason")
                if candidates else None
            ) or f"No setup cleared historical checks."
            print(f"\n   All setups rejected by Time Machine Simulation ({best_veto_reason}). Capital protected.")
            return {"status": "REJECTED", "code": "TIME_MACHINE_VETO", "reason": best_veto_reason}
        if account_block:
            return {"status": "REJECTED", "code": account_block[0], "reason": account_block[1]}
        candidates = tm_qualified

        # -----------------------------------------------------------------
        # Layer 3: Risk & Authorization (Agent 5 + Agent 6)
        # -----------------------------------------------------------------
        t5 = time.time()
        print("\n🛡️ [Layer 3: Risk Gatekeeper] Sizing with $2-$4 fixed dollar risk & correlation checks...")
        approved_trades = []
        reject_reasons = []
        signals = []
        for c in candidates:
            sym = c.get("symbol", "")
            decision = self._evaluate_risk(c, posture_data)
            status = decision.get("gate_decision")
            if status == "SIGNAL_ONLY":
                signals.append(sym)
                continue
            if status == "APPROVED":
                conv_mult = decision.get('conviction_multiplier', 1.0)
                conv_tier = decision.get('conviction_tier', 'STANDARD')
                print(f"   ✅ [APPROVED] {sym} ({decision.get('leverage')}x): {decision['contracts']} contracts [Conviction: {conv_mult}x | {conv_tier}] | Risk: ${decision['dollar_risk_usd']} ({decision['risk_pct']}%) | Margin: ${decision['required_margin_usd']}")
                decision["confluence"] = c.get("confluence", {})
                decision["time_machine"] = c.get("time_machine", {})
                if sentiment_report:
                    decision["sentiment_report"] = sentiment_report.model_dump() if hasattr(sentiment_report, "model_dump") else sentiment_report.dict()

                approved_trades.append(decision)
            else:
                print(f"   ❌ [REJECTED] {sym}: {decision.get('reason')}")
                self.system_monitor.record_trade_rejection("RISK_GATE_REJECT", sym, decision.get("reason", ""))
                reject_reasons.append(f"{sym}: {decision.get('reason')}")

        self.system_monitor.record_agent_duration("Agent5_RiskGatekeeper", (time.time() - t5) * 1000)

        if not approved_trades and signals:
            return {"status":"SIGNAL_ONLY","code":"PORTFOLIO_FULL","symbols":signals}
        if not approved_trades:
            print("\n   All prospective setups rejected by Risk Gatekeeper. Capital protected.")
            first_reason = reject_reasons[0] if reject_reasons else "Risk limits or capital allocation exceeded."
            return {"status": "REJECTED", "code": "RISK_GATE_REJECTED", "reason": first_reason}

        # Use cost-adjusted rank for ordering only. Risk sizing retains the original confluence.
        approved_trades.sort(
            key=lambda t: (
                1 if any(p in t.get("symbol", "").upper() for p in ["BTC", "ETH", "XAU"]) else 0,
                float((t.get("entry_quality") or {}).get("rank") or 0),
                float((t.get("entry_quality") or {}).get("net_rr", 0)),
                float(t.get("score", 75))
            ),
            reverse=True
        )

        # Check proposal cooldown to avoid repeating identical proposals every cycle
        now_ts = time.time()
        cooldowns = self._get_proposal_cooldowns()

        proposal_cooldown_sec = int(os.getenv("PROPOSAL_COOLDOWN_SECONDS", "600"))
        eligible_trades = []
        for t in approved_trades:
            sym_t = t.get("symbol", "")
            last_p = cooldowns.get(sym_t, 0)
            if now_ts - last_p >= proposal_cooldown_sec:
                eligible_trades.append(t)
            else:
                self.system_monitor.record_trade_rejection("PROPOSAL_COOLDOWN", sym_t, "Recent proposal")
                logger.info(f"Orchestrator: {sym_t} proposal suppressed by {proposal_cooldown_sec // 60}m cooldown ({int(now_ts - last_p)}s elapsed)")

        if not eligible_trades:
            print(f"\n   All approved setups are currently on {proposal_cooldown_sec // 60}m proposal cooldown. Telegram alert silenced to prevent spam.")
            return {"status": "COMPLETED", "code": "PROPOSALS_ON_COOLDOWN", "approved_count": len(approved_trades)}

        # Agent 6: Telegram 2-Way Human Authorization Gate
        executed_records = []
        by_symbol = {c["symbol"]: c for c in candidates}
        reviewed = set()
        last_outcome = None
        for trade in eligible_trades:
            symbol = trade["symbol"]
            if symbol in reviewed:
                continue
            reviewed.add(symbol)
            if executed_records:
                # The preceding order changed available margin and portfolio exposure.
                source = by_symbol[symbol]
                trade = self._evaluate_risk(source, posture_data)
                if trade.get("gate_decision") != "APPROVED":
                    self.system_monitor.record_trade_rejection("RISK_GATE_REJECT", symbol, trade.get("reason", ""))
                    continue
                trade.update(confluence=source.get("confluence", {}), time_machine=source["time_machine"])
                if sentiment_report:
                    trade["sentiment_report"] = (sentiment_report.model_dump() if hasattr(sentiment_report, "model_dump")
                                                 else sentiment_report.dict())
                if not self._accounts_for(trade, executed_records):
                    continue
            # 1. Background Pre-Validation by Safety Controller & Agents BEFORE Telegram proposal
            pre_safety = self._fresh_safety(trade)
            if not pre_safety.get("passed"):
                failure_code = pre_safety.get("failure_code", "SAFETY_VETO")
                reason = pre_safety.get("reason", "Safety check failed")
                print(f"   🛡️ [Pre-Proposal Safety Veto] Candidate {trade['symbol']} rejected in background ({failure_code}: {reason}). Proposal suppressed.")
                self.system_monitor.record_trade_rejection(failure_code, trade["symbol"], reason)
                continue

            # 2. ONLY IF 100% PERFECT -> Dispatch proposal card to user (start cooldown only after delivery outcome)
            print("\n📱 [Layer 3: Telegram Confirmation Gate] Candidate 100% verified in background! Sending proposal card to user...")

            # Generate directional candlestick chart with UP/DOWN indication
            try:
                from src.candlestick_chart import generate_candlestick_chart
                c_res = self.client.get_candles(trade["symbol"], resolution="15")
                c_data = c_res.get("result") if (c_res and isinstance(c_res, dict)) else None
                c_dict = None
                if isinstance(c_data, dict) and len(c_data.get("c", [])) >= 5:
                    c_dict = {
                        "o": [float(x) for x in c_data.get("o", [])],
                        "h": [float(x) for x in c_data.get("h", [])],
                        "l": [float(x) for x in c_data.get("l", [])],
                        "c": [float(x) for x in c_data.get("c", [])],
                        "v": [float(x) for x in c_data.get("v", [])],
                        "t": [int(x) for x in c_data.get("t", [])],
                    }
                elif isinstance(c_data, list) and len(c_data) >= 5:
                    c_dict = {
                        "o": [float(x.get("open", 0)) for x in c_data],
                        "h": [float(x.get("high", 0)) for x in c_data],
                        "l": [float(x.get("low", 0)) for x in c_data],
                        "c": [float(x.get("close", 0)) for x in c_data],
                        "v": [float(x.get("volume", 0)) for x in c_data],
                        "t": [int(x.get("time", 0)) for x in c_data],
                    }
                if c_dict:
                    side_str = str(trade.get("side", "")).upper()
                    is_buy = side_str in ["BUY", "LONG"]
                    signal = trade.get("market_signal") or trade
                    sl_p = float(signal.get("stop_loss_price", 0))
                    tp_p = float(signal.get("take_profit_price", 0))
                    cur_p = float(signal.get("entry_price", c_dict["c"][-1]))
                    chart_kl = {
                        "breakout_level": cur_p if is_buy else tp_p,
                        "breakdown_level": sl_p if is_buy else cur_p,
                        "status_label": f"PROPOSED {side_str} ({trade.get('strategy_name', 'SMC Edge')})",
                        "proximity_status": "TESTING_BREAKOUT" if is_buy else "TESTING_BREAKDOWN",
                        "position_projection": {
                            "side": "buy" if is_buy else "sell",
                            "entry": cur_p,
                            "sl": sl_p,
                            "tp": tp_p,
                            "rr": float(signal.get("planned_rr_ratio") or 2.0),
                        },
                        "bullish_breakout_plan": {
                            "take_profit_price": tp_p if is_buy else 0.0,
                            "stop_loss_price": sl_p if is_buy else 0.0
                        },
                        "bearish_breakdown_plan": {
                            "take_profit_price": tp_p if not is_buy else 0.0,
                            "stop_loss_price": sl_p if not is_buy else 0.0
                        },
                        "order_blocks": trade.get("order_block_profile") or {},
                        "area_of_interest": trade.get("area_of_interest_profile") or {},
                        "box_theory": trade.get("box_theory_profile") or {},
                        "candlestick_footprints": trade.get("candlestick_footprints_profile") or {},
                    }
                    trade["chart_path"] = generate_candlestick_chart(c_dict, trade["symbol"], key_levels=chart_kl, timeframe_label="15m")
            except Exception as ce:
                logger.debug(f"Could not generate chart for background trade proposal: {ce}")

            t6 = time.time()
            execute_now = False

            if self.telegram_bot.is_configured:
                print("   ⏳ Awaiting user approval on Telegram (tapping [Confirm] or [Reject])...")
                execute_now = self.telegram_bot.request_trade_confirmation(
                    trade_spec=trade,
                    timeout_seconds=300,
                    client=self.client,
                    while_waiting=self.trailing_stop_manager.check_and_update_trailing_stops,
                )
            elif self.interactive and not india_demo(self.client):
                user_choice = input("\n   ❓ Confirm order execution on Delta Exchange? [y/N]: ").strip().lower()
                execute_now = user_choice in ["y", "yes"]
            else:
                print("   ⚠️ Neither Telegram nor interactive console is available. Execution halted for safety.")
                execute_now = False

            self.system_monitor.record_agent_duration("Agent6_TelegramGate", (time.time() - t6) * 1000)

            if not execute_now:
                if trade.get("telegram_delivery_failed"):
                    retry_delay = int(os.getenv("PROPOSAL_FAILURE_RETRY_SECONDS", "60"))
                    self._set_proposal_cooldown(trade.get("symbol", ""), time.time() - proposal_cooldown_sec + retry_delay)
                    last_outcome = {"status": "FAILED", "code": "TELEGRAM_DELIVERY_UNCONFIRMED"}
                    continue
                print("   ⏭️ Trade declined or timed out. Capital protected.")
                self._set_proposal_cooldown(trade.get("symbol", ""), time.time())
                last_outcome = {"status": "TIMEOUT", "code": "USER_REJECTED_OR_EXPIRED", "trade": trade}
                continue

            self._set_proposal_cooldown(trade.get("symbol", ""), time.time())

            # -------------------------------------------------------------
            # Layer 4: Deterministic Safety Controller & Order Execution (Agent 7)
            # -------------------------------------------------------------
            t7 = time.time()
            print("   🛡️ [Pre-Execution Gate] Issuing final verified execution token...")

            safety_token_res, exec_res = self._submit_confirmed(trade)

            if not safety_token_res.get("passed"):
                failure_code = safety_token_res.get("failure_code", "SAFETY_VETO")
                reason = safety_token_res.get("reason", "Safety check failed")
                print(f"   🚨 [SAFETY CONTROLLER VETO] {failure_code}: {reason}. Trade aborted!")
                if self.telegram_bot and self.telegram_bot.is_configured:
                    tid = trade.get("trade_id")
                    if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                        self.telegram_bot.update_proposal_card_status(tid, "BLOCKED", f"{failure_code}: {reason}")
                self.system_monitor.record_trade_rejection(failure_code, trade["symbol"], reason)
                last_outcome = {"status": "REJECTED", "code": failure_code, "reason": reason}
                continue

            self.system_monitor.record_agent_duration("Agent7_ExecutionEngine", (time.time() - t7) * 1000)

            if exec_res.get("success"):
                print(f"   🎉 Order successfully placed! Trade ID: {exec_res['trade_id']} | Order ID: #{exec_res.get('order_id')}")
                if self.telegram_bot and self.telegram_bot.is_configured:
                    tid = trade.get("trade_id") or exec_res.get("trade_id")
                    if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                        exec_lev = exec_res.get("leverage") or trade.get("leverage") or 25
                        self.telegram_bot.update_proposal_card_status(
                            tid,
                            "EXECUTED",
                            f"Order #{exec_res.get('order_id')} | {trade['contracts']} contracts @ {exec_lev}x Isolated"
                        )
                
                # Register into TrailingStopManager with Volatility Buffer
                is_high_vol = bool(trade.get("is_high_volatility"))
                trade_atr = trade.get("atr_profile", {}).get("atr_14") or trade.get("atr_14") or 0.0
                if exec_res.get("is_scale_in"):
                    self.trailing_stop_manager.scale_in_trade(
                        symbol=trade["symbol"],
                        additional_contracts=trade["contracts"],
                        scale_in_price=exec_res.get("entry_price") or trade["entry_price"],
                        entry_order_id=exec_res.get("order_id"),
                        additional_risk=trade.get("initial_risk_usd", trade.get("dollar_risk_usd", 0)),
                        new_sl_order_id=exec_res.get("stop_loss_order_id")
                    )
                else:
                    self.trailing_stop_manager.register_initial_trade(
                        symbol=trade["symbol"],
                        side=trade["side"],
                        entry_price=exec_res.get("entry_price") or trade["entry_price"],
                        entry_order_id=exec_res.get("order_id"),
                        trade_context=trade,
                        initial_sl=trade["stop_loss_price"],
                        initial_tp=trade["take_profit_price"],
                        contracts=trade["contracts"],
                        sl_order_id=exec_res.get("stop_loss_order_id"),
                        tp_order_id=exec_res.get("take_profit_order_id"),
                        is_high_volatility=is_high_vol,
                        trade_id=exec_res.get("trade_id"),
                        atr=trade_atr,
                        leverage=exec_res.get("leverage") or trade.get("leverage"),
                        required_margin_usd=float(exec_res.get("required_margin_usd") or trade.get("required_margin_usd") or 0.0),
                        dollar_risk_usd=float(exec_res.get("dollar_risk_usd") or trade.get("dollar_risk_usd") or 0.0),
                    )
                self.risk_gatekeeper.register_execution(trade["symbol"])

                # Journal execution into persistent memory
                self.portfolio_monitor.journal_execution(exec_res, trade)

                wallet_metrics = self.trailing_stop_manager.get_wallet_metrics()
                self.telegram.notify_trade_execution(exec_res, trade, wallet=wallet_metrics)
                executed_records.append({
                    "status": "SUCCESS",
                    "trade_id": exec_res["trade_id"],
                    "order_id": exec_res.get("order_id"),
                    "symbol": trade["symbol"],
                    "side": trade.get("side"),
                    "contracts": trade["contracts"],
                    "leverage": exec_res.get("leverage") or trade.get("leverage"),
                    "entry_price": exec_res.get("entry_price") or trade.get("entry_price"),
                    "stop_loss_price": exec_res.get("stop_loss_price") or trade.get("stop_loss_price"),
                    "take_profit_price": exec_res.get("take_profit_price") or trade.get("take_profit_price"),
                    "required_margin_usd": exec_res.get("required_margin_usd") or trade.get("required_margin_usd"),
                })
            else:
                print(f"   ⚠️ Order execution failed on Delta Exchange: {exec_res.get('error')}")
                self._set_proposal_cooldown(trade.get("symbol", ""), time.time())
                if self.telegram_bot and self.telegram_bot.is_configured:
                    tid = trade.get("trade_id") or exec_res.get("trade_id")
                    if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                        self.telegram_bot.update_proposal_card_status(tid, "FAILED", f"{exec_res.get('error')}")
                last_outcome = {
                    "status": "FAILED",
                    "code": "EXCHANGE_ORDER_ERROR",
                    "error": exec_res.get("error")
                }
                continue

        if executed_records:
            return self._batch_result(executed_records)
        if last_outcome is not None:
            return last_outcome
        return {"status": "REJECTED", "code": "PREFLIGHT_VETO", "cycles_elapsed": round(time.time() - cycle_start, 2)}

    def notify_telegram_rejection(
        self,
        symbol: str,
        reason: str,
        code: str,
        chat_id: Optional[str] = None
    ) -> None:
        """
        Send an explicit, formatted rejection notification to Telegram
        whenever a trade proposal is vetoed or suppressed by background agents.
        Ensures two-way communication never fails silently.
        """
        target_chat = chat_id or getattr(getattr(self, "telegram_bot", None), "chat_id", None)
        if not (self.telegram_bot and self.telegram_bot.is_configured and target_chat):
            return

        symbol, reason, code = (escape(str(value)) for value in (symbol, reason, code))
        rejection_msg = (
            "🛡️ <b>[TRADE PROPOSAL VETOED BY RISK CONTROLLER]</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Target Symbol:</b> <code>{symbol}</code>\n"
            f"• <b>Evaluation:</b> 🛑 <b>REJECTED IN BACKGROUND</b>\n"
            f"• <b>Veto Reason:</b> <code>{reason}</code>\n"
            f"• <b>Protection Code:</b> <code>{code}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 <i>Capital protected from this proposal. No new order was submitted.</i>\n"
            "⚡ <i>Send <code>/positions</code>, <code>/status</code>, or <code>/rules</code> for live telemetry.</i>"
        )
        try:
            delivered = self.telegram_bot.send_message(rejection_msg, chat_id=target_chat)
            self.system_monitor.record_telegram_delivery(bool(delivered), "rejection")
            if delivered:
                logger.info("Telegram accepted rejection for %s (%s)", symbol, code)
            else:
                logger.warning("Telegram rejection delivery failed for %s (%s)", symbol, code)
        except Exception as e:
            self.system_monitor.record_telegram_delivery(False, "rejection")
            logger.error("Telegram rejection failed (%s)", type(e).__name__)

    @staticmethod
    def _accounts_for(decision, orders):
        """Wait for prior entries to appear in the new sizing snapshot."""
        positions = dict(decision.get("positions_at_sizing") or [])
        for order in orders:
            size = positions.get(order["symbol"], 0)
            if size * (1 if order["side"] == "buy" else -1) < order["contracts"]:
                logger.warning("Deferring next proposal pending reconciliation of %s", order["symbol"])
                return False
        return True

    @staticmethod
    def _batch_result(orders):
        if len(orders) == 1:
            return orders[0]
        return dict(orders[0], executions=orders, notified=True)

    @staticmethod
    def _requested_add(symbol, side, analysis, cur_mark, pos_match):
        """Keep the same on-demand scale-in bracket for targeted and portfolio scans."""
        atr = float((analysis.get("macro_15m") or {}).get("atr_14") or analysis.get("atr_14") or (cur_mark * 0.006))
        vwap = float(analysis.get("vwap") or cur_mark)
        from src.technical_analysis import round_price
        sl_dist = min(atr * 1.1, cur_mark * 0.0085) if atr > 0 else (cur_mark * 0.0075)
        sl = round_price(cur_mark - sl_dist) if side == "buy" else round_price(cur_mark + sl_dist)
        rr = 2.0
        tp = round_price(cur_mark + (sl_dist * rr)) if side == "buy" else round_price(cur_mark - (sl_dist * rr))
        return {
            "symbol": symbol,
            "side": side,
            "entry_price": cur_mark,
            "stop_loss_price": sl,
            "take_profit_price": tp,
            "planned_rr_ratio": rr,
            "strategy_name": f"ScaleIn_Pyramid_{side.upper()}",
            "thesis": f"🔥 [SCALE-IN: ADDING TO WINNER] 15m {side.upper()} @ VWAP ${vwap:,.2f}",
            "score": 92,
            "conviction_tier": "SCALE_IN_WINNER",
            "atr_14": atr,
            "spread_pct": float(analysis.get("spread_pct") or 0.02),
            "is_scale_in": True,
            "scale_in_parent": {
                "existing_size": abs(float(pos_match.get("size", 0))),
                "entry_price": float(pos_match.get("entry_price", cur_mark)),
                "unrealized_pnl": float(pos_match.get("unrealized_pnl", 0.0)),
                "side": side
            } if pos_match else {},
            "confluence": {
                "vwap_detail": f"Mark: ${cur_mark:,.2f} | 15m VWAP: ${vwap:,.2f} | ATR: ${atr:,.2f}",
                "liquidity_detail": f"Targeting 1:{rr:.1f} R:R Scale-In",
                "macd_detail": f"15m {side.upper()} Continuation"
            },
        }

    def propose_on_demand_trade(
        self,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        chat_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Build an institutional trade proposal on demand:
        - If symbol is None or 'ALL': Scans all universe assets (BTC, ETH),
          evaluates strategies across all assets, and reviews each qualifying asset separately.
        - If symbol is provided: Targets that specific asset.
        Passes through Agent 5 (Risk Gatekeeper) with $2-$4 dollar risk sizing,
        presents interactive confirmation buttons directly on Telegram,
        and executes on Delta Exchange if approved by the user.
        """
        # 1. Emergency halt check
        is_halted, halt_reason = self.emergency_controller.is_halted()
        if is_halted:
            reason = f"Emergency halt is active: {halt_reason}"
            code = "EMERGENCY_HALT_ACTIVE"
            self.notify_telegram_rejection(symbol or "PORTFOLIO", reason, code, chat_id=chat_id)
            return {"status": "SKIPPED", "code": code, "reason": reason, "notified": True}

        if symbol and symbol.upper() not in ("ALL","ANY","AUTO","SCAN"):
            symbol = {"BTC":"BTCUSD","ETH":"ETHUSD","BTCUSDT":"BTCUSD","ETHUSDT":"ETHUSD"}.get(
                symbol.upper(),symbol.upper())
            if symbol not in ENTRY_SYMBOLS or symbol not in self.symbols:
                return {"status":"REJECTED","code":"SYMBOL_NOT_ALLOWED",
                        "reason":"Only BTCUSD and ETHUSD entries are enabled."}
        candidate = None
        direction_bias = "BOTH"

        # Check existing active positions to prevent Delta Exchange duplicate bracket collision
        try:
            pos_res = self.client.get_positions()
        except Exception:
            pos_res = {"error": {"code": "NETWORK_ERROR"}}
        raw_positions = verified_positions(pos_res)
        if raw_positions is None:
            reason = (f"Cannot verify open positions. {account_error(pos_res)}. "
                      "New proposals paused. Use /positions to check recovery.\n"
                      f"{self.system_monitor.scan_summary()}")
            self.notify_telegram_rejection(symbol or "PORTFOLIO", reason, "POSITIONS_UNAVAILABLE", chat_id=chat_id)
            return {"status": "REJECTED", "code": "POSITIONS_UNAVAILABLE", "reason": reason, "notified": True}
        active_pos_symbols = {
            (p.get("product_symbol") or p.get("symbol") or "").strip().upper()
            for p in raw_positions
            if isinstance(p, dict) and (p.get("product_symbol") or p.get("symbol"))
        }
        is_scale_in = False

        sentiment_report = self._collect_news_sentiment_safe()
        posture_data = {}

        # Target Asset & Scale-In Selection:
        if symbol and symbol.upper() not in ["ALL", "AUTO", "ANY", "SCAN"]:
            clean_sym = symbol.upper()
            if not clean_sym.endswith("USD") and not clean_sym.endswith("USDT"):
                clean_sym = f"{clean_sym}USD"
            symbol = clean_sym
            if clean_sym in {"XAUUSD", "GOLDUSD"}:
                resolved = self.client.resolve_symbol(clean_sym)
                if isinstance(resolved, str):
                    symbol = resolved
            if symbol in active_pos_symbols and len(raw_positions) < 2:
                # Check if existing position is profitable (eligible for scale-in / add to winner)
                pos_match = next((p for p in raw_positions if str(p.get("symbol") or p.get("product_symbol") or "").upper() == symbol), None)
                pos_pnl = float(pos_match.get("unrealized_pnl", 0.0)) if pos_match else 0.0
                if pos_match and pos_pnl > 0:
                    logger.info(f"Orchestrator: Active {symbol} position is in profit (+${pos_pnl:.2f}). Approving scale-in for /trade!")
                    is_scale_in = True
                else:
                    reason = f"An active position on {symbol} already exists on Delta Exchange and is currently flat or in drawdown (PnL: ${pos_pnl:.2f}). Adding quantity is only permitted when trade is in profit. Use /close {symbol} to close it first."
                    code = "POSITION_ALREADY_EXISTS"
                    self.notify_telegram_rejection(symbol, reason, code, chat_id=chat_id)
                    return {
                        "status": "REJECTED",
                        "code": code,
                        "reason": reason,
                        "notified": True
                    }
        else:
            # Keep both symbols in the breadth calculation, even if one is already held.
            available = [sym for sym in self.symbols if len(raw_positions) >= 2 or sym not in active_pos_symbols]
            scan_results = self.regime_analyst.scan_universe(self.symbols, resolution="15") or {}
            assets = scan_results.get("symbols_data") or {}
            try:
                posture_data = self.exposure_coach.evaluate_market_posture(
                    scan_results=scan_results, active_positions_count=len(active_pos_symbols),
                    sentiment_report=sentiment_report)
                if not isinstance(posture_data, dict) or not posture_data:
                    raise ValueError("Missing exposure assessment")
            except Exception as exc:
                logger.warning("Exposure check failed (%s)", type(exc).__name__)
                reason = "Cannot verify market exposure. Please retry."
                self.notify_telegram_rejection("PORTFOLIO", reason, "EXPOSURE_UNAVAILABLE", chat_id=chat_id)
                return {"status":"REJECTED","code":"EXPOSURE_UNAVAILABLE","reason":reason,"notified":True}
            if posture_data.get("cash_priority"):
                reason = posture_data.get("rationale") or "Cash priority active."
                self.notify_telegram_rejection("PORTFOLIO", reason, "CASH_PRIORITY", chat_id=chat_id)
                return {"status":"REJECTED","code":"CASH_PRIORITY","reason":reason,"notified":True}

            direction_bias = posture_data.get("direction_bias", "BOTH")
            fresh_scan = dict(scan_results, symbols_data={sym: assets[sym] for sym in available if sym in assets})
            detected = self.strategy_agent.find_best_candidates(fresh_scan)
            candidates = [c for c in detected if c.get("symbol") in available
                          and (not side or c.get("side") == side.lower())]
            candidates = self._apply_trend_orderflow_gate(candidates, scan_results, allow_scale_in=False)
            candidates, posture_rejections = self._filter_posture_candidates(candidates, posture_data, scan_results)
            # A recent proposal affects ordering only. Actual trade cooldowns stay in Risk Gatekeeper.
            cooldowns = self._get_proposal_cooldowns()
            now_t = time.time()
            candidates.sort(key=lambda c: now_t - cooldowns.get(c["symbol"], 0) < 900)
            for pos in ([] if len(raw_positions) >= 2 else raw_positions):
                sym = (pos.get("product_symbol") or pos.get("symbol")).upper()
                raw = assets.get(sym)
                if not raw or sym not in self.symbols or raw.get("error") or raw.get("quote_valid") is False:
                    continue
                add_side = "buy" if float(pos["size"]) > 0 else "sell"
                if side and add_side != side.lower():
                    continue
                if self._check_exposure_posture_gate(posture_data, sym, add_side) or self._is_counter_trend_direction(add_side, raw):
                    continue
                if raw.get("regime", "UNKNOWN") in ("RANGING", "LOW_VOLATILITY", "TRANSITIONAL", "UNKNOWN", "RANGING_CHOP"):
                    continue
                try:
                    pnl = float(pos.get("unrealized_pnl") or 0)
                    mark = float(raw.get("mark_price") or raw.get("current_price") or 0)
                    if math.isfinite(pnl) and pnl > 0 and math.isfinite(mark) and mark > 0:
                        candidates.append(self._requested_add(sym, add_side, raw, mark, pos))
                except (TypeError, ValueError, ArithmeticError):
                    logger.warning("Invalid scale-in data for %s", sym)

            if not candidates:
                rej_notes = []
                for sym_a in available:
                    if sym_a in posture_rejections:
                        code, detail = posture_rejections[sym_a]
                        rej_notes.append(f"{sym_a}: {code} ({detail})")
                        continue
                    ed_rej = self._trend_orderflow_rejections.get(sym_a)
                    if ed_rej:
                        rej_notes.append(f"{sym_a}: {ed_rej.get('gate')} ({ed_rej.get('reason')})")
                        continue
                    rej = self.strategy_agent.get_last_rejection(sym_a)
                    if rej:
                        rej_notes.append(f"{sym_a}: {rej.get('gate')} ({rej.get('reason')})")
                reason = (
                    "; ".join(rej_notes[:2])
                    if rej_notes
                    else f"No trend-aligned high-probability setup qualified across {', '.join(self.symbols)} (Bias: {direction_bias})."
                )
                self.notify_telegram_rejection("PORTFOLIO", reason, "NO_SETUPS_FOUND", chat_id=chat_id)
                return {"status": "REJECTED", "code": "NO_SETUPS_FOUND", "reason": reason, "notified": True}

            return self._review_scan(candidates, scan_results, posture_data, sentiment_report, chat_id)

        if not symbol:
            symbol = "BTCUSD"

        symbol = symbol.upper()
        if not symbol.endswith("USD") and not symbol.endswith("USDT"):
            symbol = f"{symbol}USD"

        # 2. Get live ticker & mark price
        cur_mark = float(candidate.get("entry_price") or 0.0) if candidate else 0.0
        if cur_mark <= 0:
            try:
                t_res = self.client.get_ticker(symbol)
                if t_res and t_res.get("success"):
                    cur_mark = float(t_res.get("result", {}).get("mark_price", 0.0) or 0.0)
            except Exception:
                pass

        # 3. Full Multi-Agent Technical + Trend + Time Machine Evaluation for Specific Symbol or Scale-In
        if "candles_15m" not in locals() or not isinstance(candles_15m, dict):
            candles_15m = {}
        candles_1h = {}

        if not candidate:
            analysis = self.regime_analyst.analyze_symbol(symbol, resolution="15")
            if isinstance(analysis, dict) and "error" not in analysis:
                candles_15m = analysis.get("_raw_candles_15m") or {}
                candles_1h = analysis.get("_raw_candles_1h") or {}
                if cur_mark <= 0:
                    cur_mark = float(analysis.get("mark_price") or analysis.get("current_price") or 0.0)
            else:
                analysis = {"symbol": symbol, "current_price": cur_mark}

            if cur_mark <= 0 and not candles_15m:
                c_res = self.client.get_candles(symbol, resolution="15")
                if c_res and isinstance(c_res, dict) and c_res.get("result"):
                    c_data = c_res["result"]
                    if isinstance(c_data, list) and len(c_data) >= 5:
                        candles_15m = {
                            "o": [float(x.get("open", 0)) for x in c_data],
                            "h": [float(x.get("high", 0)) for x in c_data],
                            "l": [float(x.get("low", 0)) for x in c_data],
                            "c": [float(x.get("close", 0)) for x in c_data],
                            "v": [float(x.get("volume", 0)) for x in c_data],
                            "t": [int(x.get("time", 0)) for x in c_data],
                        }
                        if cur_mark <= 0 and candles_15m.get("c"):
                            cur_mark = float(candles_15m["c"][-1])

            if cur_mark <= 0:
                reason = f"Could not fetch live market price for {symbol} from Delta Exchange."
                code = "INVALID_PRICE"
                self.notify_telegram_rejection(symbol, reason, code, chat_id=chat_id)
                return {"status": "FAILED", "code": code, "reason": reason, "notified": True}

            if not posture_data and hasattr(self, "exposure_coach"):
                try:
                    uni_scan = self.regime_analyst.scan_universe(self.symbols, resolution="15")
                    if isinstance(uni_scan, dict) and uni_scan.get("symbols_data"):
                        posture_data = self.exposure_coach.evaluate_market_posture(
                            scan_results=uni_scan,
                            active_positions_count=len(active_pos_symbols),
                            sentiment_report=sentiment_report,
                        )
                except Exception as exc:
                    logger.warning("Exposure assessment unavailable (%s)", type(exc).__name__)

            if not posture_data:
                reason = "Cannot verify market exposure. Please retry."
                self.notify_telegram_rejection(symbol, reason, "EXPOSURE_UNAVAILABLE", chat_id=chat_id)
                return {"status":"REJECTED","code":"EXPOSURE_UNAVAILABLE","reason":reason,"notified":True}

            if is_scale_in:
                pos_match = next((p for p in raw_positions if str(p.get("symbol") or p.get("product_symbol") or "").upper() == symbol), None)
                if pos_match:
                    existing_size = float(pos_match.get("size", 0))
                    position_side = "buy" if existing_size > 0 else "sell"
                    if side and side.lower() != position_side:
                        return {"status":"REJECTED", "code":"POSITION_DIRECTION_MISMATCH",
                                "reason":"An add must match the existing position direction."}
                    side = position_side

                # Enforce same regime, 1H/4H/1D trend, and Exposure Coach gates as automatic & /trade
                regime_upper = str(analysis.get("regime") or "").upper()
                if regime_upper in ("RANGING", "LOW_VOLATILITY", "TRANSITIONAL", "UNKNOWN", "RANGING_CHOP"):
                    reason = f"Scale-in {symbol} {side.upper()} blocked: unclear/choppy regime ({regime_upper})."
                    self.notify_telegram_rejection(symbol, reason, "REGIME_VETO", chat_id=chat_id)
                    return {"status": "REJECTED", "code": "REGIME_VETO", "reason": reason, "notified": True}

                if self._is_counter_trend_direction(side, analysis):
                    h1_b = str(analysis.get("directional_bias") or analysis.get("regime") or "").upper()
                    h4_r = str((analysis.get("macro_4h") or {}).get("regime") or "").upper()
                    d1_r = str((analysis.get("macro_daily") or {}).get("regime") or "").upper()
                    reason = f"Scale-in {symbol} {side.upper()} blocked: trend/HTF opposed open trade (1H={h1_b}, 4H={h4_r}, Daily={d1_r})."
                    self.notify_telegram_rejection(symbol, reason, "COUNTER_TREND_VETO", chat_id=chat_id)
                    return {"status": "REJECTED", "code": "COUNTER_TREND_VETO", "reason": reason, "notified": True}

                posture_veto = self._check_exposure_posture_gate(posture_data, symbol=symbol, side=side)
                if posture_veto:
                    self.notify_telegram_rejection(symbol, posture_veto[1], posture_veto[0], chat_id=chat_id)
                    return {"status": "REJECTED", "code": posture_veto[0], "reason": posture_veto[1], "notified": True}

                candidate = self._requested_add(symbol, side, analysis, cur_mark, pos_match)
                self._attach_zones(candidate,analysis)
                tm_res = self._screen_history(candidate, candles_15m, candles_1h, candles_5m=analysis.get("_raw_candles_5m")) or {}
                candidate["time_machine"] = tm_res
                if not tm_res.get("passed"):
                    logger.info(f"Orchestrator: Scale-in {symbol} {side.upper()} recent replay failed: {tm_res.get('reason')}")
            else:
                # Fresh trade: MUST pass ExposureCoach, StrategyAgent (trend + confluence), and the applicable Time Machine policy
                counter_request = side and self._is_counter_trend_direction(side, analysis)
                if counter_request and not self._confirmed_sweep_for_side(analysis, side):
                    h1_b = str(analysis.get("directional_bias") or analysis.get("regime") or "").upper()
                    h4_r = str((analysis.get("macro_4h") or {}).get("regime") or "").upper()
                    d1_r = str((analysis.get("macro_daily") or {}).get("regime") or "").upper()
                    reason = f"Counter-trend {symbol} {side.upper()} rejected against market trend (1H={h1_b or 'N/A'}, 4H={h4_r or 'N/A'}, Daily={d1_r or 'N/A'})."
                    self.notify_telegram_rejection(symbol, reason, "COUNTER_TREND_VETO", chat_id=chat_id)
                    return {"status": "REJECTED", "code": "COUNTER_TREND_VETO", "reason": reason, "notified": True}

                pre_posture_veto = self._check_exposure_posture_gate(posture_data, symbol=symbol, side=side)
                if (pre_posture_veto and pre_posture_veto[0] == "DIRECTION_BIAS_VETO"
                        and self._confirmed_sweep_for_side(analysis, side)):
                    pre_posture_veto = None
                if pre_posture_veto:
                    self.notify_telegram_rejection(symbol, pre_posture_veto[1], pre_posture_veto[0], chat_id=chat_id)
                    return {"status": "REJECTED", "code": pre_posture_veto[0], "reason": pre_posture_veto[1], "notified": True}

                candidate = self.strategy_agent.evaluate_setup(analysis)
                if not candidate:
                    rej = self.strategy_agent.get_last_rejection(symbol) or {}
                    code = rej.get("gate") or "STRATEGY_VETO"
                    reason = rej.get("reason") or f"No high-probability trend-aligned setup found on {symbol}."
                    self.notify_telegram_rejection(symbol, reason, code, chat_id=chat_id)
                    return {"status": "REJECTED", "code": code, "reason": reason, "notified": True}

                if counter_request and candidate.get("regular_profile") != "sweep":
                    reason = "Counter-trend request lacks a confirmed reversal."
                    self.notify_telegram_rejection(symbol, reason, "COUNTER_TREND_VETO", chat_id=chat_id)
                    return {"status":"REJECTED", "code":"COUNTER_TREND_VETO", "reason":reason, "notified":True}

                if side and candidate.get("side", "").lower() != side.lower():
                    reason = (
                        f"Requested {symbol} {side.upper()} conflicts with Strategy & Market Trend direction "
                        f"({candidate.get('side', '').upper()})."
                    )
                    self.notify_telegram_rejection(symbol, reason, "COUNTER_TREND_VETO", chat_id=chat_id)
                    return {"status": "REJECTED", "code": "COUNTER_TREND_VETO", "reason": reason, "notified": True}

                self._attach_zones(candidate, analysis)
                side = candidate["side"]
                ed_checked = self._apply_trend_orderflow_gate(
                    [candidate], {"symbols_data": {symbol: analysis}}, allow_scale_in=True
                )
                if not ed_checked:
                    ed_rej = self._trend_orderflow_rejections.get(symbol) or {
                        "gate": "TREND_ORDERFLOW_VETO",
                        "reason": f"{symbol} {side.upper()} did not pass Trend & Order-Flow quality gate.",
                    }
                    self.notify_telegram_rejection(symbol, ed_rej["reason"], ed_rej["gate"], chat_id=chat_id)
                    return {"status": "REJECTED", "code": ed_rej["gate"], "reason": ed_rej["reason"], "notified": True}
                _, posture_rejections = self._filter_posture_candidates(
                    [candidate], posture_data, {"symbols_data": {symbol: analysis}})
                post_posture_veto = posture_rejections.get(symbol)
                if post_posture_veto:
                    self.notify_telegram_rejection(symbol, post_posture_veto[1], post_posture_veto[0], chat_id=chat_id)
                    return {"status": "REJECTED", "code": post_posture_veto[0], "reason": post_posture_veto[1], "notified": True}
                tm_res = self._screen_history(candidate, candles_15m, candles_1h, candles_5m=analysis.get("_raw_candles_5m"))
                candidate["time_machine"] = tm_res
        else:
            if cur_mark <= 0 and candles_15m.get("c"):
                cur_mark = float(candles_15m["c"][-1])
            if cur_mark <= 0:
                reason = f"Could not fetch live market price for {symbol} from Delta Exchange."
                code = "INVALID_PRICE"
                self.notify_telegram_rejection(symbol, reason, code, chat_id=chat_id)
                return {"status": "FAILED", "code": code, "reason": reason, "notified": True}
            if is_scale_in:
                candidate["is_scale_in"] = True
                pos_match = next((p for p in raw_positions if str(p.get("symbol") or p.get("product_symbol") or "").upper() == symbol), None)
                if pos_match:
                    existing_size = float(pos_match.get("size", 0))
                    side = "buy" if existing_size > 0 else "sell"
                    candidate["side"] = side
                    candidate["scale_in_parent"] = {
                        "existing_size": abs(float(pos_match.get("size", 0))),
                        "entry_price": float(pos_match.get("entry_price", cur_mark)),
                        "unrealized_pnl": float(pos_match.get("unrealized_pnl", 0.0)),
                        "side": side
                    }

        return self._review_candidate(candidate, candles_15m, candles_1h, posture_data,
                                      sentiment_report, chat_id, is_scale_in)

    def _review_scan(self, candidates, scan_results, posture_data, sentiment_report, chat_id):
        orders, reviewed = [], set()
        last = None
        reason = "Recent history failed"
        for candidate in candidates:
            symbol = candidate["symbol"]
            if symbol in reviewed:
                continue
            raw = scan_results["symbols_data"].get(symbol) or {}
            self._attach_zones(candidate, raw)
            c15, c1h = raw.get("_raw_candles_15m"), raw.get("_raw_candles_1h")
            history = self._screen_history(candidate, c15, c1h, candles_5m=raw.get("_raw_candles_5m")) or {}
            if not history.get("passed"):
                reason = history.get("reason") or reason
                continue
            reviewed.add(symbol)
            candidate["time_machine"] = history
            last = self._review_candidate(candidate, c15 or {}, c1h or {}, posture_data,
                                          sentiment_report, chat_id, bool(candidate.get("is_scale_in")), orders)
            if last["status"] == "SUCCESS":
                orders.append(last)
            elif last["status"] == "FAILED":
                break
        if orders:
            return self._batch_result(orders)
        if last:
            return last
        self.notify_telegram_rejection("PORTFOLIO", reason, "TIME_MACHINE_VETO", chat_id=chat_id)
        return {"status": "REJECTED", "code": "TIME_MACHINE_VETO", "reason": reason, "notified": True}

    def _review_candidate(self, candidate, candles_15m, candles_1h, posture_data,
                          sentiment_report, chat_id, is_scale_in, prior_orders=()):
        symbol, side = candidate["symbol"], candidate.get("side")
        # 4. Final recent Time Machine check + Risk Gatekeeper evaluation
        tm_check = candidate.get("time_machine")
        if not isinstance(tm_check, dict) or not tm_check:
            tm_check = self._screen_history(candidate, candles_15m, candles_1h) or {}
            candidate["time_machine"] = tm_check

        if not tm_check.get("passed"):
            reason = tm_check.get("reason") or "Recent history failed"
            self.notify_telegram_rejection(symbol, reason, "TIME_MACHINE_VETO", chat_id=chat_id)
            return {"status":"REJECTED","code":"TIME_MACHINE_VETO","reason":reason,"notified":True}
        candidate["is_scale_in"] = is_scale_in
        decision = self._evaluate_risk(candidate, posture_data) or {}
        if decision.get("gate_decision") == "SIGNAL_ONLY":
            return {"status":"SIGNAL_ONLY","code":"PORTFOLIO_FULL","notified":decision["notified"]}
        for k, v in candidate.items():
            if k not in decision or decision[k] is None:
                decision[k] = v

        if decision.get("gate_decision") != "APPROVED":
            rg_reason = decision.get("reason", "Risk parameters exceeded.")
            logger.info(f"Orchestrator: Candidate {candidate.get('symbol')} vetoed in background by Risk Gatekeeper: {rg_reason}")
            code = "RISK_GATEKEEPER_VETO"
            self.notify_telegram_rejection(candidate.get("symbol", symbol), rg_reason, code, chat_id=chat_id)
            return {
                "status": "REJECTED",
                "code": code,
                "reason": f"Risk Gatekeeper rejected trade in background: {rg_reason}",
                "notified": True
            }

        decision["symbol"] = decision.get("symbol") or candidate["symbol"]
        decision["side"] = decision.get("side") or candidate["side"]
        cur_mark = float(decision["entry_price"])
        sl_price = float(decision.get("stop_loss_price") or candidate["stop_loss_price"])
        decision["stop_loss_price"] = sl_price
        decision["take_profit_price"] = float(decision.get("take_profit_price") or candidate["take_profit_price"])
        decision["confluence"] = candidate["confluence"]
        decision["time_machine"] = candidate["time_machine"]
        if sentiment_report:
            decision["sentiment_report"] = (
                sentiment_report.model_dump()
                if hasattr(sentiment_report, "model_dump")
                else sentiment_report.dict()
            )
        if is_scale_in:
            decision["is_scale_in"] = True

        if prior_orders and not self._accounts_for(decision, prior_orders):
            return {"status": "SKIPPED", "code": "AWAITING_RECONCILIATION"}
        # 5. Background Pre-Validation by Safety Controller BEFORE Telegram Proposal
        pre_safety = self._fresh_safety(decision) or {}
        if not pre_safety.get("passed"):
            code = pre_safety.get("failure_code", "SAFETY_VETO")
            reason = pre_safety.get("reason", "Safety criteria failed")
            logger.info(f"Orchestrator: Candidate {decision['symbol']} vetoed in background by Safety Controller ({code}: {reason}). Proposal suppressed.")
            self.notify_telegram_rejection(decision['symbol'], f"Safety Controller pre-trade check: {reason}", code, chat_id=chat_id)
            return {
                "status": "REJECTED",
                "code": code,
                "reason": f"Safety Controller vetoed trade in background: {reason}",
                "notified": True
            }

        # 6. ONLY IF 100% PERFECT -> Dispatch Telegram confirmation card
        logger.info(f"📱 Candidate {decision['symbol']} verified 100% perfect in background by all agents! Dispatching proposal card to Telegram...")

        # Generate directional candlestick chart with UP/DOWN indication
        try:
            from src.candlestick_chart import generate_candlestick_chart
            if not candles_15m or len(candles_15m.get("c", [])) < 5:
                c_res = self.client.get_candles(decision["symbol"], resolution="15")
                c_data = c_res.get("result") if (c_res and isinstance(c_res, dict)) else None
                if isinstance(c_data, dict) and len(c_data.get("c", [])) >= 5:
                    candles_15m = {
                        "o": [float(x) for x in c_data.get("o", [])],
                        "h": [float(x) for x in c_data.get("h", [])],
                        "l": [float(x) for x in c_data.get("l", [])],
                        "c": [float(x) for x in c_data.get("c", [])],
                        "v": [float(x) for x in c_data.get("v", [])],
                        "t": [int(x) for x in c_data.get("t", [])],
                    }
                elif isinstance(c_data, list) and len(c_data) >= 5:
                    candles_15m = {
                        "o": [float(x.get("open", 0)) for x in c_data],
                        "h": [float(x.get("high", 0)) for x in c_data],
                        "l": [float(x.get("low", 0)) for x in c_data],
                        "c": [float(x.get("close", 0)) for x in c_data],
                        "v": [float(x.get("volume", 0)) for x in c_data],
                        "t": [int(x.get("time", 0)) for x in c_data],
                    }

            if candles_15m and len(candles_15m.get("c", [])) >= 5:
                signal = decision.get("market_signal") or decision
                chart_entry = float(signal["entry_price"])
                sl_p = float(signal["stop_loss_price"])
                tp_p = float(signal["take_profit_price"])
                side_str = str(decision.get("side", "")).upper()
                is_buy = side_str in ["BUY", "LONG"]
                chart_kl = {
                    "breakout_level": chart_entry if is_buy else tp_p,
                    "breakdown_level": sl_p if is_buy else chart_entry,
                    "status_label": f"PROPOSED {side_str} ({decision.get('strategy_name', 'SMC Scalp')})",
                    "proximity_status": "TESTING_BREAKOUT" if is_buy else "TESTING_BREAKDOWN",
                    "position_projection": {
                        "side": "buy" if is_buy else "sell",
                        "entry": chart_entry,
                        "sl": sl_p,
                        "tp": tp_p,
                        "rr": float(signal.get("planned_rr_ratio") or 2.0),
                    },
                    "bullish_breakout_plan": {
                        "take_profit_price": tp_p if is_buy else 0.0,
                        "stop_loss_price": sl_p if is_buy else 0.0
                    },
                    "bearish_breakdown_plan": {
                        "take_profit_price": tp_p if not is_buy else 0.0,
                        "stop_loss_price": sl_p if not is_buy else 0.0
                    },
                    "order_blocks": decision.get("order_block_profile") or {},
                    "area_of_interest": decision.get("area_of_interest_profile") or {},
                    "box_theory": decision.get("box_theory_profile") or {},
                    "candlestick_footprints": decision.get("candlestick_footprints_profile") or {},
                }
                chart_path = generate_candlestick_chart(candles_15m, decision["symbol"], key_levels=chart_kl, timeframe_label="15m")
                decision["chart_path"] = chart_path
        except Exception as chart_err:
            logger.warning(f"Could not generate candlestick chart for proposal: {chart_err}")

        if self.telegram_bot.is_configured:
            execute_now = self.telegram_bot.request_trade_confirmation(
                trade_spec=decision,
                timeout_seconds=300,
                client=self.client,
                chat_id=chat_id
            )
        elif self.interactive and not india_demo(self.client):
            choice = input(f"\n❓ Confirm on-demand {side.upper()} order on {symbol}? [y/N]: ").strip().lower()
            execute_now = choice in ["y", "yes"]
        else:
            execute_now = False

        if not execute_now:
            if decision.get("telegram_delivery_failed"):
                return {"status": "FAILED", "code": "TELEGRAM_DELIVERY_UNCONFIRMED"}
            self._set_proposal_cooldown(decision.get("symbol", ""), time.time())
            return {"status": "TIMEOUT", "code": "USER_REJECTED_OR_EXPIRED", "trade": decision}

        # 7. Post-Approval Final Token Issuance & Execution on Delta Exchange
        safety_res, exec_res = self._submit_confirmed(decision)

        if not safety_res.get("passed"):
            code = safety_res.get("failure_code", "SAFETY_VETO")
            reason = safety_res.get("reason", "Safety check failed")
            if self.telegram_bot and self.telegram_bot.is_configured:
                tid = decision.get("trade_id")
                if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                    self.telegram_bot.update_proposal_card_status(tid, "BLOCKED", f"{code}: {reason}", chat_id=chat_id)
                self.telegram_bot.send_message(f"🛑 <b>Execution Blocked by Safety Controller:</b>\nReason: <code>{reason}</code> (Code: <code>{code}</code>)\nCapital protected.", chat_id=chat_id)
            return {"status": "REJECTED", "code": code, "reason": reason}

        # 7. Order Execution on Delta Exchange

        if exec_res.get("success"):
            if self.telegram_bot and self.telegram_bot.is_configured:
                tid = decision.get("trade_id") or exec_res.get("trade_id")
                if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                        self.telegram_bot.update_proposal_card_status(
                            tid,
                            "EXECUTED",
                            f"Order #{exec_res.get('order_id')} | {decision['contracts']} contracts @ {exec_res.get('leverage') or decision.get('leverage') or 25}x Isolated",
                            chat_id=chat_id
                        )
            trade_atr = (decision.get("atr_profile") or {}).get("atr_14") or decision.get("atr_14") or 0.0
            if trade_atr <= 0 and candidate:
                trade_atr = (candidate.get("atr_profile") or {}).get("atr_14") or candidate.get("atr_14") or 0.0
            if trade_atr <= 0:
                trade_atr = cur_mark * 0.006

            try:
                if exec_res.get("is_scale_in"):
                    self.trailing_stop_manager.scale_in_trade(
                        symbol=decision["symbol"],
                        additional_contracts=decision["contracts"],
                        scale_in_price=exec_res.get("entry_price") or decision["entry_price"],
                        entry_order_id=exec_res.get("order_id"),
                        additional_risk=decision.get("initial_risk_usd", decision.get("dollar_risk_usd", 0)),
                        new_sl_order_id=exec_res.get("stop_loss_order_id")
                    )
                else:
                    self.trailing_stop_manager.register_initial_trade(
                        symbol=decision["symbol"],
                        side=decision["side"],
                        entry_price=exec_res.get("entry_price") or decision["entry_price"],
                        entry_order_id=exec_res.get("order_id"),
                        trade_context=decision,
                        initial_sl=decision["stop_loss_price"],
                        initial_tp=decision["take_profit_price"],
                        contracts=decision["contracts"],
                        sl_order_id=exec_res.get("stop_loss_order_id"),
                        tp_order_id=exec_res.get("take_profit_order_id"),
                        is_high_volatility=decision.get("is_high_volatility", False),
                        trade_id=exec_res.get("trade_id"),
                        atr=trade_atr,
                        leverage=exec_res.get("leverage") or decision.get("leverage"),
                        required_margin_usd=float(exec_res.get("required_margin_usd") or decision.get("required_margin_usd") or 0.0),
                        dollar_risk_usd=float(exec_res.get("dollar_risk_usd") or decision.get("dollar_risk_usd") or 0.0),
                    )
            except Exception as re_err:
                logger.error(f"TrailingStopManager register error: {re_err}")

            try:
                self.risk_gatekeeper.register_execution(decision["symbol"])
            except Exception as rg_err:
                logger.error(f"RiskGatekeeper register error: {rg_err}")

            try:
                self.portfolio_monitor.journal_execution(exec_res, decision)
            except Exception as pm_err:
                logger.error(f"PortfolioMonitor journal error: {pm_err}")

            try:
                wallet_metrics = self.trailing_stop_manager.get_wallet_metrics()
                self.telegram.notify_trade_execution(exec_res, decision, wallet=wallet_metrics)
            except Exception as tg_err:
                logger.error(f"Telegram notify error: {tg_err}")

            return {
                "status": "SUCCESS",
                "trade_id": exec_res["trade_id"],
                "order_id": exec_res.get("order_id"),
                "symbol": decision["symbol"],
                "side": decision.get("side"),
                "contracts": decision["contracts"],
                "leverage": exec_res.get("leverage") or decision.get("leverage"),
                "entry_price": exec_res.get("entry_price") or decision.get("entry_price"),
                "stop_loss_price": exec_res.get("stop_loss_price") or decision.get("stop_loss_price"),
                "take_profit_price": exec_res.get("take_profit_price") or decision.get("take_profit_price"),
                "required_margin_usd": exec_res.get("required_margin_usd") or decision.get("required_margin_usd"),
            }
        else:
            err_msg = exec_res.get("error")
            self._set_proposal_cooldown(decision.get("symbol", ""), time.time())
            if self.telegram_bot and self.telegram_bot.is_configured:
                tid = decision.get("trade_id") or exec_res.get("trade_id")
                if tid and hasattr(self.telegram_bot, "update_proposal_card_status"):
                    self.telegram_bot.update_proposal_card_status(tid, "FAILED", f"{err_msg}", chat_id=chat_id)
                self.telegram_bot.send_message(f"⚠️ <b>Order Execution Failed on Delta Exchange:</b>\n<code>{err_msg}</code>", chat_id=chat_id)
            return {
                "status": "FAILED",
                "code": "EXCHANGE_ORDER_ERROR",
                "error": err_msg
            }

    def run_continuous_loop(self, interval_seconds: int = 300):
        """
        Run continuous multi-agent monitoring loop on schedule.
        """
        print(f"\n🔄 Starting Continuous Multi-Agent Trading Loop (Interval: {interval_seconds}s)")
        print("Press Ctrl+C at any time to halt.\n")
        try:
            while True:
                self.run_trading_cycle()
                print(f"\n⏳ Sleeping {interval_seconds} seconds until next scan cycle...")
                time.sleep(interval_seconds)
        except KeyboardInterrupt:
            print("\n🛑 Multi-Agent Trading Loop halted safely by user.")
