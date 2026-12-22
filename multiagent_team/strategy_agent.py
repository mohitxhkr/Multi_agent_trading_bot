"""
Agent 4: Strategy Agent (Alpha Generator & Technical Decision Engine).
Evaluates multi-timeframe market regime intelligence (1H, 15M, 5M, 1M) and generates
high-conviction trade setups using deterministic Smart Money Concepts (SMC):
- 1H Market Direction, EMA 50/200 Trend, ATR Volatility & ADX Strength
- 15M Market Structure, Break of Structure (BOS), Change of Character (CHOCH),
  Liquidity Sweeps (BSL/SSL), Fair Value Gaps (FVG) & 50% Consequent Encroachment (CE)
- 5M Primary Setup Confirmation & Volume Trigger
- 1M Optional Execution Refinement
- Asset-Specific Calibration (BTC, ETH, SOL, XRP, XAU)
- 100-Point Normalized Confluence Scoring with Mandatory Hard Vetoes
- Risk-to-reward targets and technical invalidation stops.
"""

import json
import os
from typing import Dict, Any, List, Optional, Tuple
import time
import math
from src.config import system_config
import logging

from multiagent_team.adaptive_learning import AdaptiveLearningEngine
from src.technical_analysis import (
    calculate_ema,
    calculate_rsi,
    calculate_atr,
    calculate_vwap,
    detect_fair_value_gaps,
    analyze_liquidity_pools_and_sweeps
)

logger = logging.getLogger("strategy-agent")


def confluence_score(raw: float) -> float:
    """Keep the existing tiers through 90 and scale additional evidence gradually."""
    if raw <= 90:
        return max(0, int(raw))
    # Thirty extra points use half the remaining scale. This is a ranking
    # score, not a probability. Never round a finite score up to 100.
    extra = raw - 90
    return min(99.99, round(90 + 10 * extra / (30 + extra), 2))


# =============================================================================
# ASSET-SPECIFIC CONFIGURATIONS
# =============================================================================

ASSET_CONFIGS: Dict[str, Dict[str, Any]] = {
    "BTCUSD": {
        "symbol": "BTCUSD",
        "max_spread_pct": 0.05,       # Institutional liquidity on BTC
        "target_rr_ratio": 2.0,
        "min_confluence_score": 80,   # High-conviction primary alpha floor
        "atr_stop_min_mult": 0.30,
        "atr_stop_max_mult": 1.80,
        "fvg_min_gap_pct": 0.03,
        "pivot_window": 2,
        "is_primary": True,
        "priority_tier": 1
    },
    "ETHUSD": {
        "symbol": "ETHUSD",
        "max_spread_pct": 0.07,
        "target_rr_ratio": 2.0,
        "min_confluence_score": 80,   # High-conviction primary alpha floor
        "atr_stop_min_mult": 0.30,
        "atr_stop_max_mult": 1.80,
        "fvg_min_gap_pct": 0.04,
        "pivot_window": 2,
        "is_primary": True,
        "priority_tier": 1
    },
    "XAUUSD": {
        "symbol": "XAUUSD",
        "max_spread_pct": 0.10,       # Gold market microstructure
        "target_rr_ratio": 2.0,
        "min_confluence_score": 84,   # Stricter filter on Gold to avoid chop
        "atr_stop_min_mult": 0.30,
        "atr_stop_max_mult": 1.80,
        "fvg_min_gap_pct": 0.03,
        "pivot_window": 2,
        "is_primary": True,
        "priority_tier": 1
    },
    "SOLUSD": {
        "symbol": "SOLUSD",
        "max_spread_pct": 0.12,       # Higher altcoin volatility & spread
        "target_rr_ratio": 2.0,
        "min_confluence_score": 85,   # Only A+ altcoin setups
        "atr_stop_min_mult": 0.30,
        "atr_stop_max_mult": 1.80,
        "fvg_min_gap_pct": 0.05,
        "pivot_window": 2,
        "is_primary": False,
        "priority_tier": 2
    },
    "XRPUSD": {
        "symbol": "XRPUSD",
        "max_spread_pct": 0.15,
        "target_rr_ratio": 2.0,
        "min_confluence_score": 85,
        "atr_stop_min_mult": 0.30,
        "atr_stop_max_mult": 1.80,
        "fvg_min_gap_pct": 0.05,
        "pivot_window": 2,
        "is_primary": False,
        "priority_tier": 2
    },
    "DEFAULT": {
        "symbol": "DEFAULT",
        "max_spread_pct": 0.15,
        "target_rr_ratio": 2.0,
        "min_confluence_score": 85,
        "atr_stop_min_mult": 0.30,
        "atr_stop_max_mult": 1.80,
        "fvg_min_gap_pct": 0.04,
        "pivot_window": 2,
        "is_primary": False,
        "priority_tier": 2
    }
}


def get_asset_config(symbol: Optional[str]) -> Dict[str, Any]:
    """Retrieve asset configuration with fallback to DEFAULT."""
    if not symbol:
        return ASSET_CONFIGS["DEFAULT"]
    sym = symbol.upper()
    if any(g in sym for g in ["XAU", "PAXG", "GOLD"]):
        return ASSET_CONFIGS["XAUUSD"]
    for key, cfg in ASSET_CONFIGS.items():
        if key in sym:
            return cfg
    return ASSET_CONFIGS["DEFAULT"]


# =============================================================================
# DETERMINISTIC SMART MONEY CONCEPTS (SMC) & MULTI-TIMEFRAME UTILITIES
# =============================================================================

def detect_fractal_pivots(
    highs: List[float],
    lows: List[float],
    window: int = 2
) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    """
    Detect confirmed fractal pivot highs and lows with strictly zero lookahead.
    A pivot at bar i is only confirmed after 'window' subsequent bars have fully closed.
    """
    n = len(highs)
    pivot_highs: List[Tuple[int, float]] = []
    pivot_lows: List[Tuple[int, float]] = []

    if n < (window * 2 + 1):
        return pivot_highs, pivot_lows

    # Only evaluate pivots up to n - 1 - window (confirmed pivots only)
    for i in range(window, n - window):
        # Pivot High
        is_p_high = True
        for w in range(1, window + 1):
            if highs[i] <= highs[i - w] or highs[i] <= highs[i + w]:
                is_p_high = False
                break
        if is_p_high:
            pivot_highs.append((i, highs[i]))

        # Pivot Low
        is_p_low = True
        for w in range(1, window + 1):
            if lows[i] >= lows[i - w] or lows[i] >= lows[i + w]:
                is_p_low = False
                break
        if is_p_low:
            pivot_lows.append((i, lows[i]))

    return pivot_highs, pivot_lows


def analyze_market_structure_bos_choch(
    highs: List[float],
    lows: List[float],
    closes: List[float],
    opens: Optional[List[float]] = None,
    pivot_window: int = 2
) -> Dict[str, Any]:
    """
    Deterministic Break of Structure (BOS) and Change of Character (CHOCH) Engine.
    - BOS: Candle close breaking prior swing pivot in the direction of the trend.
    - CHOCH: Candle close breaking the most recent counter-trend swing pivot, signaling reversal.
    - Candle-close confirmation required; wick-only breaches are not structural breaks.
    """
    n = len(closes)
    if n < 20:
        return {
            "trend": "NEUTRAL",
            "bos_detected": False,
            "choch_detected": False,
            "structure_type": "INSUFFICIENT_DATA",
            "recent_swing_high": 0.0,
            "recent_swing_low": 0.0
        }

    pivot_highs, pivot_lows = detect_fractal_pivots(highs, lows, window=pivot_window)

    recent_swing_high = pivot_highs[-1][1] if pivot_highs else max(highs[-15:])
    recent_swing_low = pivot_lows[-1][1] if pivot_lows else min(lows[-15:])

    # Establish baseline structural trend from consecutive swing points
    trend = "NEUTRAL"
    if len(pivot_highs) >= 2 and len(pivot_lows) >= 2:
        hh = pivot_highs[-1][1] > pivot_highs[-2][1]
        hl = pivot_lows[-1][1] > pivot_lows[-2][1]
        lh = pivot_highs[-1][1] < pivot_highs[-2][1]
        ll = pivot_lows[-1][1] < pivot_lows[-2][1]

        if hh and hl:
            trend = "BULLISH"
        elif lh and ll:
            trend = "BEARISH"

    current_close = closes[-1]
    prev_close = closes[-2] if n >= 2 else current_close

    bos_detected = False
    choch_detected = False
    structure_type = "ALIGNED_STRUCTURE"

    if trend == "BULLISH":
        # Bullish BOS: Candle close exceeds previous swing high
        if current_close > recent_swing_high and prev_close <= recent_swing_high:
            bos_detected = True
            structure_type = "BULLISH_BOS"
        # Bearish CHOCH: Candle close breaks below previous higher low
        elif current_close < recent_swing_low and prev_close >= recent_swing_low:
            choch_detected = True
            trend = "BEARISH_REVERSAL"
            structure_type = "BEARISH_CHOCH"

    elif trend == "BEARISH":
        # Bearish BOS: Candle close breaks below previous swing low
        if current_close < recent_swing_low and prev_close >= recent_swing_low:
            bos_detected = True
            structure_type = "BEARISH_BOS"
        # Bullish CHOCH: Candle close breaks above previous lower high
        elif current_close > recent_swing_high and prev_close <= recent_swing_high:
            choch_detected = True
            trend = "BULLISH_REVERSAL"
            structure_type = "BULLISH_CHOCH"

    else:
        # Neutral market: check for initial breakout
        if current_close > recent_swing_high:
            bos_detected = True
            trend = "BULLISH"
            structure_type = "BULLISH_BREAKOUT"
        elif current_close < recent_swing_low:
            bos_detected = True
            trend = "BEARISH"
            structure_type = "BEARISH_BREAKDOWN"

    return {
        "trend": trend,
        "bos_detected": bos_detected,
        "choch_detected": choch_detected,
        "structure_type": structure_type,
        "recent_swing_high": round(recent_swing_high, 4),
        "recent_swing_low": round(recent_swing_low, 4),
        "pivot_highs_count": len(pivot_highs),
        "pivot_lows_count": len(pivot_lows)
    }


def analyze_1h_market_context(
    candles_1h: Optional[Dict[str, Any]],
    current_price: float
) -> Dict[str, Any]:
    """
    1H Timeframe Market Direction & Volatility Analysis.
    Evaluates Higher Highs / Lows, EMA 50 / 200, ATR volatility, and trend strength.
    """
    if not candles_1h or len(candles_1h.get("c", [])) < 20:
        return {
            "direction": "NEUTRAL",
            "regime": "NEUTRAL",
            "volatility": "NORMAL",
            "ema50": 0.0,
            "ema200": 0.0,
            "atr_14": 0.0,
            "adx_strength": "MODERATE"
        }

    c_1h = [float(x) for x in candles_1h["c"]]
    h_1h = [float(x) for x in candles_1h["h"]]
    l_1h = [float(x) for x in candles_1h["l"]]
    n = len(c_1h)

    ema50 = calculate_ema(c_1h, 50)[-1] if n >= 50 else calculate_ema(c_1h, 21)[-1]
    ema200 = calculate_ema(c_1h, 200)[-1] if n >= 200 else ema50
    atrs = calculate_atr(h_1h, l_1h, c_1h, 14)
    atr_14 = atrs[-1] if atrs else 0.0
    atr_pct = (atr_14 / current_price * 100.0) if current_price > 0 else 0.0

    volatility = "HIGH_VOLATILITY" if atr_pct > 3.0 else ("LOW_VOLATILITY" if atr_pct < 0.8 else "NORMAL")

    # Direction assessment from price and EMA 50/200
    if current_price > ema50 and ema50 >= ema200:
        direction = "BULLISH"
        regime = "STRONG_BULLISH"
    elif current_price > ema50:
        direction = "BULLISH"
        regime = "MILD_BULLISH"
    elif current_price < ema50 and ema50 <= ema200:
        direction = "BEARISH"
        regime = "STRONG_BEARISH"
    elif current_price < ema50:
        direction = "BEARISH"
        regime = "MILD_BEARISH"
    else:
        direction = "NEUTRAL"
        regime = "NEUTRAL_RANGEBOUND"

    return {
        "direction": direction,
        "regime": regime,
        "volatility": volatility,
        "ema50": round(ema50, 4),
        "ema200": round(ema200, 4),
        "atr_14": round(atr_14, 4),
        "atr_pct": round(atr_pct, 2)
    }


# =============================================================================
# STRATEGY AGENT CORE IMPLEMENTATION
# =============================================================================

def structure_points(structure, side):
    """Score closed-bar evidence. Missing or opposing structure earns nothing."""
    direction = "BULLISH" if side == "buy" else "BEARISH"
    kind = structure.get("structure_type")
    if kind == "ALIGNED_STRUCTURE":
        return 10 if structure.get("trend") == direction else 0
    if not str(kind).startswith(direction + "_"):
        return 0
    return 20 + (5 if structure.get("choch_detected") else 4 if structure.get("bos_detected") else 0)


def regular_profile(name, side, structure, retest, sweep, reversal):
    """Only detector-backed candidates can use the specialist rules."""
    label = name.upper()
    if "IMPULSE" in label or "MOMENTUM" in label:
        return "impulse"
    if "BREAKOUT" in label or "BREAKDOWN" in label:
        return "breakout"
    if sweep:
        return "sweep"
    if reversal:
        return "reversal"
    direction = "BULLISH" if side == "buy" else "BEARISH"
    if "FVG" in label:
        return "retest" if retest == direction + "_FVG_RETEST" else "unconfirmed_fvg"
    if "PULLBACK" in label:
        return "pullback"
    if structure.get("bos_detected"):
        return "breakout"
    return "continuation"


REGULAR_FLOORS = {"impulse": 95, "breakout": 93, "unconfirmed_fvg": 95,
                  "sweep": 82, "reversal": 93, "retest": 80,
                  "pullback": 80, "continuation": 75}


def confirmed_sweep(liquidity, side):
    expected = "BULLISH_SSL_SWEEP" if side == "buy" else "BEARISH_BSL_SWEEP"
    return liquidity.get("sweep_type") == expected and bool(
        liquidity.get("mss_confirmed") or
        (liquidity.get("liquidity_structure") == "SWEEP_WICK_REJECTION" and liquidity.get("volume_confirmed"))
    )


def reversal_trap(side, op, high, low, close):
    span = max(high - low, 1e-6)
    upper, lower = high - max(op, close), min(op, close) - low
    if side == "buy":
        return (upper / span >= 0.4 and upper >= 1.8 * lower) or (op - close) / span >= 0.55
    return (lower / span >= 0.4 and lower >= 1.8 * upper) or (close - op) / span >= 0.55


class StrategyAgent:
    """
    Agent 4: Strategy Agent (Alpha Generator).
    Generates high-conviction scalping setups through multi-timeframe SMC analysis,
    transparent normalized confluence scoring, and strict hard veto separation.
    """

    def __init__(
        self,
        target_rr_ratio: float = 2.0,
        max_allowed_spread_pct: float = 0.15,
        adaptive_learner: Optional[AdaptiveLearningEngine] = None, *, demo_costs: bool = False
    ):
        self.demo_costs = demo_costs
        self.target_rr_ratio = max(target_rr_ratio, 2.0 if demo_costs else system_config.min_reward_to_risk)
        self.max_allowed_spread_pct = max_allowed_spread_pct
        self.adaptive_learner = adaptive_learner or AdaptiveLearningEngine()
        self.last_rejections: Dict[str, Dict[str, Any]] = {}
        self.last_swept_levels: Dict[str, float] = {}

    def get_last_rejection(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Retrieve the last rejection details for a symbol."""
        return self.last_rejections.get(symbol)

    def _record_rejection(self, symbol: str, reason: str, gate: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Store structured rejection telemetry."""
        logger.warning(f"StrategyAgent VETO on {symbol} [{gate}]: {reason}")
        self.last_rejections[symbol] = {
            "symbol": symbol,
            "timestamp": time.time(),
            "gate": gate,
            "reason": reason,
            "metadata": metadata or {}
        }

    def evaluate_setup(
        self,
        analysis: Dict[str, Any],
        candles_5m: Optional[Dict[str, Any]] = None,
        candles_1m: Optional[Dict[str, Any]] = None,
        forced_side: Optional[str] = None,
        skip_sweep_reversal: bool = False
    ) -> Optional[Dict[str, Any]]:
        """
        Evaluate a single symbol analysis and generate a trade proposal ONLY if high-probability edge exists.
        Separates Hard Rejection Gates from Normalized Confluence Scoring.
        Returns a qualified trade setup dictionary, or None if rejected.
        """
        symbol = str(analysis.get("symbol") or "BTCUSD").upper()
        cfg = get_asset_config(symbol)
        is_primary = cfg["is_primary"]
        priority_tag = "PRIMARY" if is_primary else "SECONDARY"

        # Check existing upstream setup or raw candle fallback
        hp_setup = analysis.get("high_probability_setup") or {}
        has_hp = bool(hp_setup.get("qualified"))

        if analysis.get("quote_valid") is False:
            issue = analysis.get("quote_issue", "unavailable")
            self._record_rejection(symbol, f"Exchange quote rejected ({issue})", "QUOTE_VETO")
            return None
        current_price = float(analysis.get("current_price") or hp_setup.get("entry_price") or 0.0)
        spread_pct = float(analysis.get("spread_pct") or 0.0)

        # ---------------------------------------------------------------------
        # 1. Hard Rejection Gates (Vetoes)
        # ---------------------------------------------------------------------
        # Hard Veto A: Major economic news / abnormal volatility spike
        if analysis.get("news_blocked"):
            reason = str(analysis.get("news_reason") or "News block active.")
            self._record_rejection(symbol, reason, "NEWS_VETO")
            return None

        # Hard Veto B: Excessive bid-ask spread / illiquid book
        max_spread = cfg["max_spread_pct"]
        if not math.isfinite(spread_pct) or not 0 <= spread_pct <= min(max_spread, self.max_allowed_spread_pct):
            reason = f"Spread {spread_pct}% exceeds asset maximum allowed {max_spread}%"
            self._record_rejection(symbol, reason, "SPREAD_VETO", {"spread_pct": spread_pct, "max_spread": max_spread})
            return None

        # Hard Veto C: Zero or unreadable current price
        if current_price <= 0:
            self._record_rejection(symbol, "Current price is non-positive or unavailable.", "PRICE_VETO")
            return None

        # ---------------------------------------------------------------------
        # 2. Multi-Timeframe Structural Ingestion & SMC Analysis
        # ---------------------------------------------------------------------
        candles_15m = analysis.get("_raw_candles_15m") or {}
        candles_1h = analysis.get("_raw_candles_1h") or {}

        macro_1h_ctx = analyze_1h_market_context(candles_1h, current_price)
        h1_dir = macro_1h_ctx["direction"]

        macro_15m = analysis.get("macro_15m") or {}
        atr_15m = float(macro_15m.get("atr_14") or hp_setup.get("atr_14") or analysis.get("atr_14") or 0.0)
        if atr_15m <= 0:
            atr_15m = current_price * 0.005  # Conservative 0.50% fallback if ATR uncalculated

        # 15M SMC Analysis
        c_15m = [float(x) for x in candles_15m.get("c", [])]
        h_15m = [float(x) for x in candles_15m.get("h", [])]
        l_15m = [float(x) for x in candles_15m.get("l", [])]
        o_15m = [float(x) for x in candles_15m.get("o", [])]

        smc_15m = analyze_market_structure_bos_choch(
            highs=h_15m, lows=l_15m, closes=c_15m, opens=o_15m, pivot_window=cfg["pivot_window"]
        ) if len(c_15m) >= 20 else {
            "trend": "NEUTRAL", "bos_detected": False, "choch_detected": False,
            "structure_type": "NORMAL", "recent_swing_high": 0.0, "recent_swing_low": 0.0
        }

        macro_4h_reg = str((analysis.get("macro_4h") or {}).get("regime") or "").upper()
        macro_daily_reg = str((analysis.get("macro_daily") or {}).get("regime") or "").upper()
        reg_label = str(analysis.get("regime") or "").upper()
        dir_bias = str(analysis.get("directional_bias") or "").upper()

        # Resolve Trade Side (from hp_setup, confirmed liquidity sweep reversal, or structural signals)
        liq_ctx = analysis.get("liquidity") or {}
        liq_15m_ctx = macro_15m.get("liquidity") or {}
        hp_strat_upper = str(hp_setup.get("strategy") or hp_setup.get("strategy_name") or "").upper()
        ssl_sweep_mss = any(confirmed_sweep(ctx, "buy") for ctx in (liq_ctx, liq_15m_ctx))
        bsl_sweep_mss = any(confirmed_sweep(ctx, "sell") for ctx in (liq_ctx, liq_15m_ctx))

        v_15m = [float(x) for x in candles_15m.get("v", [])]
        # Fast Sure-Shot Counter-Trend Reversal Detector (strong displacement + volume surge + structural/OB/MACD flip)
        fast_bull_rev = False
        fast_bear_rev = False
        if len(c_15m) >= 5 and len(o_15m) >= 5 and len(h_15m) >= 5 and len(l_15m) >= 5:
            _o, _h, _l, _c = o_15m[-1], h_15m[-1], l_15m[-1], c_15m[-1]
            _rng = max(_h - _l, 1e-6)
            _body = abs(_c - _o)
            _body_ratio = _body / _rng
            _min_disp = max(1.10 * atr_15m, current_price * 0.0040)
            _avg_vol = (sum(v_15m[-10:-1]) / len(v_15m[-10:-1])) if len(v_15m) >= 10 else 0.0
            _vol_ok = (_avg_vol <= 0) or (len(v_15m) >= 1 and v_15m[-1] >= 1.20 * _avg_vol)
            _macd_15m = (macro_15m.get("macd") or {}) if macro_15m else {}
            _m15_bull = _macd_15m.get("crossover") == "BULLISH_CROSS" or _macd_15m.get("bias") == "BULLISH"
            _m15_bear = _macd_15m.get("crossover") == "BEARISH_CROSS" or _macd_15m.get("bias") == "BEARISH"
            _ob_15m_r = (macro_15m.get("order_blocks") or {}) if macro_15m else {}
            _bull_conf = smc_15m["choch_detected"] or _m15_bull or _ob_15m_r.get("retest_type") == "BULLISH_OB_RETEST"
            _bear_conf = smc_15m["choch_detected"] or _m15_bear or _ob_15m_r.get("retest_type") == "BEARISH_OB_RETEST"
            if _c > _o and _body >= _min_disp and _body_ratio >= 0.55 and _vol_ok and _bull_conf:
                fast_bull_rev = True
            elif _c < _o and _body >= _min_disp and _body_ratio >= 0.55 and _vol_ok and _bear_conf:
                fast_bear_rev = True

        is_fast_reversal = False
        side = forced_side or hp_setup.get("side")
        if (forced_side and hp_setup.get("side") and hp_setup.get("side") != forced_side) or skip_sweep_reversal:
            has_hp = False
            hp_setup = {}
        if skip_sweep_reversal:
            ssl_sweep_mss = False
            bsl_sweep_mss = False
            fast_bull_rev = False
            fast_bear_rev = False
            hp_strat_upper = ""
        if not side:
            if ssl_sweep_mss:
                side = "buy"
            elif bsl_sweep_mss:
                side = "sell"
            elif smc_15m["choch_detected"]:
                cand_side = "buy" if "BULLISH" in smc_15m["structure_type"] else "sell"
                if (cand_side == "buy" and h1_dir != "BEARISH" and "BEARISH" not in macro_4h_reg) or (
                    cand_side == "sell" and h1_dir != "BULLISH" and "BULLISH" not in macro_4h_reg
                ):
                    side = cand_side
            if not side:
                if smc_15m["trend"] == "BULLISH" and h1_dir != "BEARISH" and "BEARISH" not in macro_4h_reg:
                    side = "buy"
                elif smc_15m["trend"] == "BEARISH" and h1_dir != "BULLISH" and "BULLISH" not in macro_4h_reg:
                    side = "sell"
                elif h1_dir == "BULLISH":
                    side = "buy"
                elif h1_dir == "BEARISH":
                    side = "sell"
                else:
                    # Slow-Grind Drift Fallback (captures steady low-volatility downside/upside grinds)
                    _ema9 = float(macro_15m.get("ema_9") or analysis.get("ema_9") or 0.0)
                    _ema21 = float(macro_15m.get("ema_21") or analysis.get("ema_21") or 0.0)
                    _vwap = float(analysis.get("vwap") or 0.0)
                    _macd15 = (macro_15m.get("macd") or {}) if macro_15m else {}
                    if _ema9 > 0 and _ema21 > 0:
                        if _ema9 < _ema21 and (_vwap <= 0 or current_price <= _vwap) and _macd15.get("bias") != "BULLISH" and "BULLISH" not in macro_4h_reg:
                            side = "sell"
                        elif _ema9 > _ema21 and (_vwap <= 0 or current_price >= _vwap) and _macd15.get("bias") != "BEARISH" and "BEARISH" not in macro_4h_reg:
                            side = "buy"
                    if not side and fast_bull_rev:
                        side = "buy"
                        is_fast_reversal = True
                    elif not side and fast_bear_rev:
                        side = "sell"
                        is_fast_reversal = True
                    if not side:
                        self._record_rejection(symbol, "Unclear directional regime (1H & 15M Neutral without trigger).", "REGIME_VETO")
                        return None

        # Verified Liquidity Sweep Reversals & Sure-Shot Fast Reversals may trade against prior trend if trap-free
        is_sweep_reversal = (
            ("SWEEP" in hp_strat_upper or "TRAP" in hp_strat_upper or "REVERSAL" in hp_strat_upper)
            or (side == "buy" and ssl_sweep_mss)
            or (side == "sell" and bsl_sweep_mss)
        )
        if not is_fast_reversal:
            is_fast_reversal = (side == "buy" and fast_bull_rev) or (side == "sell" and fast_bear_rev)
        is_reversal_trade = is_sweep_reversal or is_fast_reversal

        # Hard Veto C2: Strict Trend Alignment (Exempt verified Liquidity Sweep Reversals that trade against the prior trend)
        bull_conflict = (
            h1_dir == "BEARISH"
            or "BEARISH" in dir_bias
            or "BEARISH" in reg_label
            or "TRENDING_DOWN" in reg_label
            or "TREND_DOWN" in reg_label
            or "BREAKDOWN" in reg_label
            or ("BEARISH" in macro_4h_reg and h1_dir != "BULLISH" and "BULLISH" not in dir_bias)
            or ("BEARISH" in macro_daily_reg and "BULLISH" not in macro_4h_reg and h1_dir != "BULLISH")
        )
        bear_conflict = (
            h1_dir == "BULLISH"
            or "BULLISH" in dir_bias
            or "BULLISH" in reg_label
            or "TRENDING_UP" in reg_label
            or "TREND_UP" in reg_label
            or "BREAKOUT" in reg_label
            or ("BULLISH" in macro_4h_reg and h1_dir != "BEARISH" and "BEARISH" not in dir_bias)
            or ("BULLISH" in macro_daily_reg and "BEARISH" not in macro_4h_reg and h1_dir != "BEARISH")
        )
        if not is_reversal_trade:
            if side == "buy" and bull_conflict:
                if fast_bull_rev:
                    is_fast_reversal = True
                    is_reversal_trade = True
                else:
                    reason = (
                        f"Counter-trend LONG vetoed against market trend "
                        f"(1H={h1_dir}, 4H={macro_4h_reg or 'N/A'}, Daily={macro_daily_reg or 'N/A'}, Regime={reg_label or 'N/A'})."
                    )
                    self._record_rejection(symbol, reason, "COUNTER_TREND_VETO")
                    return None
            if side == "sell" and bear_conflict and not is_reversal_trade:
                if fast_bear_rev:
                    is_fast_reversal = True
                    is_reversal_trade = True
                else:
                    reason = (
                        f"Counter-trend SHORT vetoed against market trend "
                        f"(1H={h1_dir}, 4H={macro_4h_reg or 'N/A'}, Daily={macro_daily_reg or 'N/A'}, Regime={reg_label or 'N/A'})."
                    )
                    self._record_rejection(symbol, reason, "COUNTER_TREND_VETO")
                    return None

            # Hard Veto C3: Avoid directionless chop unless slow-drift EMA/SMC alignment exists
            if (
                not is_reversal_trade
                and reg_label in ("RANGE_BOUND", "RANGING_CHOP", "CHOPPY_NOISE", "VOLATILITY_COMPRESSION")
                and h1_dir == "NEUTRAL"
                and smc_15m["trend"] == "NEUTRAL"
                and "BULLISH" not in macro_4h_reg
                and "BEARISH" not in macro_4h_reg
            ):
                reason = f"Choppy/rangebound regime ({reg_label}) with no 1H/4H directional trend."
                self._record_rejection(symbol, reason, "CHOP_REGIME_VETO")
                return None
        if is_reversal_trade:
            # Reversal Trap Verification: ensure the sweep reversal itself is NOT a fake bounce/drop trap
            expected_sweep = "BULLISH_SSL_SWEEP" if side == "buy" else "BEARISH_BSL_SWEEP"
            sweep_extreme = 0.0
            if liq_15m_ctx.get("sweep_type") == expected_sweep and liq_15m_ctx.get("sweep_wick_extreme"):
                sweep_extreme = float(liq_15m_ctx.get("sweep_wick_extreme") or 0.0)
            elif liq_ctx.get("sweep_type") == expected_sweep and liq_ctx.get("sweep_wick_extreme"):
                sweep_extreme = float(liq_ctx.get("sweep_wick_extreme") or 0.0)
            if sweep_extreme > 0:
                if (side == "buy" and current_price < sweep_extreme) or (side == "sell" and current_price > sweep_extreme):
                    reason = f"Reversal Trap detected on {symbol}: price (${current_price:.2f}) violated sweep extreme (${sweep_extreme:.2f})."
                    self._record_rejection(symbol, reason, "REVERSAL_TRAP_VETO")
                    if forced_side is None and ((side == "buy" and (h1_dir == "BEARISH" or "BEARISH" in macro_4h_reg)) or (side == "sell" and (h1_dir == "BULLISH" or "BULLISH" in macro_4h_reg))):
                        return self.evaluate_setup(analysis, candles_5m=candles_5m, candles_1m=candles_1m, forced_side=("sell" if side == "buy" else "buy"))
                    return None
            if len(c_15m) >= 2:
                _h15, _l15, _o15, _c15 = h_15m[-1], l_15m[-1], o_15m[-1], c_15m[-1]
                trapped = reversal_trap(side, _o15, _h15, _l15, _c15)
                if side == "buy" and trapped:
                    reason = f"Reversal Trap detected on {symbol}: BUY reversal rejected by upper wick or strong bearish 15m close."
                    self._record_rejection(symbol, reason, "REVERSAL_TRAP_VETO")
                    if forced_side is None:
                        if h1_dir == "BEARISH" or "BEARISH" in macro_4h_reg:
                            return self.evaluate_setup(analysis, candles_5m=candles_5m, candles_1m=candles_1m, forced_side="sell", skip_sweep_reversal=True)
                        elif h1_dir == "BULLISH" or "BULLISH" in macro_4h_reg:
                            return self.evaluate_setup(analysis, candles_5m=candles_5m, candles_1m=candles_1m, forced_side="buy", skip_sweep_reversal=True)
                    return None
                if side == "sell" and trapped:
                    reason = f"Reversal Trap detected on {symbol}: SELL reversal absorbed by lower wick or strong bullish 15m close."
                    self._record_rejection(symbol, reason, "REVERSAL_TRAP_VETO")
                    if forced_side is None:
                        if h1_dir == "BULLISH" or "BULLISH" in macro_4h_reg:
                            return self.evaluate_setup(analysis, candles_5m=candles_5m, candles_1m=candles_1m, forced_side="buy", skip_sweep_reversal=True)
                        elif h1_dir == "BEARISH" or "BEARISH" in macro_4h_reg:
                            return self.evaluate_setup(analysis, candles_5m=candles_5m, candles_1m=candles_1m, forced_side="sell", skip_sweep_reversal=True)
                    return None
            logger.info(f"StrategyAgent: Allowing {symbol} {side.upper()} Liquidity Sweep Reversal against prior trend.")

        # Setup entry, stop loss, and take profit calculation
        entry = float(hp_setup.get("entry_price") or current_price)

        # Hard Veto D: Extreme entry price deviation
        # For scalping executions, allow entry at current_price or tight limit pullback within 1.50% (or 1.2x ATR)
        if entry > 0 and current_price > 0:
            price_dev_pct = abs(current_price - entry) / entry * 100.0
            max_drift = max(1.50, round((atr_15m * 1.2 / entry) * 100.0, 2))
            if price_dev_pct > max_drift:
                reason = f"Price has drifted {price_dev_pct:.2f}% from optimal entry ${entry:.2f} (max allowed {max_drift:.2f}%)"
                self._record_rejection(symbol, reason, "ENTRY_DRIFT_VETO", {"deviation_pct": price_dev_pct})
                return None
            elif price_dev_pct > 0.30:
                # Calibrate execution entry to current_price for instant actionable fill
                entry = current_price

        if analysis.get("quote_valid"):
            executable = float(analysis["ask_price" if side == "buy" else "bid_price"])
            if abs(executable - entry) * 100 > entry * system_config.max_price_drift_pct:
                self._record_rejection(symbol, "Quote moved beyond entry tolerance", "ENTRY_DRIFT_VETO")
                return None
            entry = executable

        # Determine Technical Invalidation Stop Loss
        sl = float(hp_setup.get("stop_loss_price") or 0.0)
        tp = float(hp_setup.get("take_profit_price") or 0.0)

        # If SL not provided by hp_setup, derive tightly from Order Block / swing structure or ATR
        ob_1h_pre = analysis.get("order_blocks") or {}
        ob_15m_pre = (macro_15m.get("order_blocks") if macro_15m else {}) or {}
        active_ob_pre = (ob_15m_pre.get("active_retest_ob") if ob_15m_pre.get("retest_active") else None) or (
            ob_1h_pre.get("active_retest_ob") if ob_1h_pre.get("retest_active") else None
        )
        if sl <= 0 or sl == entry:
            if side == "buy":
                if active_ob_pre and active_ob_pre.get("type") == "BULLISH_OB" and float(active_ob_pre.get("low", 0)) < entry:
                    sl = float(active_ob_pre["low"]) - (0.15 * atr_15m)
                else:
                    raw_support = smc_15m["recent_swing_low"] if smc_15m["recent_swing_low"] > 0 else (entry - 0.70 * atr_15m)
                    sl = max(raw_support - (0.15 * atr_15m), entry - (0.95 * atr_15m))
                    sl = min(sl, entry - min(max(0.55 * atr_15m, entry * 0.0065), 1.50 * atr_15m))
                if is_reversal_trade and sweep_extreme > 0 and (entry - sweep_extreme) <= (1.60 * atr_15m):
                    sl = min(sl, sweep_extreme - (0.15 * atr_15m))
            else:
                if active_ob_pre and active_ob_pre.get("type") == "BEARISH_OB" and float(active_ob_pre.get("high", 0)) > entry:
                    sl = float(active_ob_pre["high"]) + (0.15 * atr_15m)
                else:
                    raw_resistance = smc_15m["recent_swing_high"] if smc_15m["recent_swing_high"] > 0 else (entry + 0.70 * atr_15m)
                    sl = min(raw_resistance + (0.15 * atr_15m), entry + (0.95 * atr_15m))
                    sl = max(sl, entry + min(max(0.55 * atr_15m, entry * 0.0065), 1.50 * atr_15m))
                if is_reversal_trade and sweep_extreme > 0 and (sweep_extreme - entry) <= (1.60 * atr_15m):
                    sl = max(sl, sweep_extreme + (0.15 * atr_15m))

        # Hard Veto E: Stop Loss Orientation (must run before Tight SL Cap so inverted SLs are never silently flipped)
        if side == "buy" and sl >= entry:
            reason = f"Structural stop loss (${sl:.4f}) is above or at entry (${entry:.4f}) for buy order."
            self._record_rejection(symbol, reason, "INVALID_SL_VETO")
            return None
        elif side == "sell" and sl <= entry:
            reason = f"Structural stop loss (${sl:.4f}) is below or at entry (${entry:.4f}) for sell order."
            self._record_rejection(symbol, reason, "INVALID_SL_VETO")
            return None

        # Tight SL Cap: keep SL low (<= min(1.30 * ATR, 0.95% of entry)) for maximum risk efficiency
        max_sl_dist = min(1.30 * atr_15m, entry * 0.0095) if (atr_15m > 0 and entry > 0) else (entry * 0.0095)
        if entry > 0 and max_sl_dist > 0 and abs(entry - sl) > max_sl_dist:
            sl = round(entry - max_sl_dist, 4) if side == "buy" else round(entry + max_sl_dist, 4)

        stop_distance = abs(entry - sl)
        atr_multiple = round(stop_distance / atr_15m, 2) if atr_15m > 0 else 1.0

        # Hard Veto F: Sub-ATR micro-stop or excessively loose stop
        min_atr_mult = cfg["atr_stop_min_mult"]
        max_atr_mult = cfg["atr_stop_max_mult"]
        stop_pct = (stop_distance / entry) if entry > 0 else 0.0

        # Micro-stop protection: reject only if stop is both sub-ATR AND dangerously tight (< 0.35%)
        if atr_multiple < min_atr_mult and stop_pct < 0.0035:
            reason = f"Stop loss distance (${stop_distance:.2f}) is only {atr_multiple:.2f}x ATR (< {min_atr_mult:.2f}x ATR of ${atr_15m:.2f}). Highly vulnerable to noise stop-outs."
            self._record_rejection(symbol, reason, "MICRO_STOP_VETO", {"atr_multiple": atr_multiple, "min_required": min_atr_mult})
            return None
        if atr_multiple > max_atr_mult:
            reason = f"Stop loss distance (${stop_distance:.2f}) is {atr_multiple:.2f}x ATR (> {max_atr_mult:.2f}x ATR of ${atr_15m:.2f}). Exceeds acceptable volatility risk bounds."
            self._record_rejection(symbol, reason, "LOOSE_STOP_VETO", {"atr_multiple": atr_multiple, "max_allowed": max_atr_mult})
            return None

        # Take Profit and Achievable R:R Calibration (Strict minimum 1:2 R:R)
        atr_pct_15m = (atr_15m / entry) if entry > 0 else 0.005
        is_slow_grind = atr_pct_15m < 0.0045
        target_rr = max(self.target_rr_ratio, cfg["target_rr_ratio"])
        sign = 1 if side == "buy" else -1
        min_tp_dist = target_rr * stop_distance
        if tp > 0 and sign * (tp - entry) <= 0:
            self._record_rejection(symbol, f"Target outside viable range for {target_rr:g}R", "INSUFFICIENT_RR_VETO")
            return None
        # Use the configured target multiple consistently for regular proposals.
        distance = min_tp_dist
        tp = entry + sign * distance
        planned_rr = distance / stop_distance

        # Hard Veto G2: Fee-Clearing Minimum Target Move (>= 0.45% so small slow-grind scalps clear round-trip fees)
        tp_move_pct = abs(tp - entry) / entry if entry > 0 else 0.0
        fee_floor = 0.0045
        if getattr(self,"demo_costs",False) and symbol in ("BTCUSD","ETHUSD"):
            from paper_scalp.worker import TAKER, PROFILES
            fee_floor = 2*(TAKER+PROFILES[symbol][3]) + spread_pct/100
        if tp_move_pct < fee_floor:
            reason = f"Take-profit distance ({tp_move_pct * 100:.2f}%) is below {fee_floor*100:.4f}% estimated cost floor."
            self._record_rejection(symbol, reason, "INSUFFICIENT_TP_FOR_FEES_VETO", {"tp_move_pct": round(tp_move_pct * 100, 3)})
            return None

        # ---------------------------------------------------------------------
        # 3. 100-Point Normalized Confluence Scoring Model
        # ---------------------------------------------------------------------
        thesis = hp_setup.get("thesis") or f"SMC Institutional {side.upper()} setup verified."

        # Category A: 1H Macro Context
        score_1h = 0
        if (side == "buy" and h1_dir == "BULLISH") or (side == "sell" and h1_dir == "BEARISH"):
            score_1h += 12
        elif h1_dir == "NEUTRAL":
            score_1h += 7
        else:
            score_1h -= 5

        if macro_1h_ctx["volatility"] == "NORMAL":
            score_1h += 3

        # Category B: 15M Market Structure & BOS/CHOCH
        structure_type = smc_15m.get("structure_type", "NORMAL")
        score_15m = structure_points(smc_15m, side)

        # Category C: Liquidity Sweep & Anti-Trap Confluence
        liq = analysis.get("liquidity") or {}
        sweep_type = liq.get("sweep_type") or "NONE"
        mss_confirmed = liq.get("mss_confirmed", False)
        nearest_bsl = float(liq.get("nearest_bsl") or 0.0)
        nearest_ssl = float(liq.get("nearest_ssl") or 0.0)
        liq_structure = liq.get("liquidity_structure", "BALANCED_LIQUIDITY_CORE")
        bull_trap = bool(liq.get("bull_trap_detected", False) or sweep_type == "BEARISH_BSL_SWEEP")
        bear_trap = bool(liq.get("bear_trap_detected", False) or sweep_type == "BULLISH_SSL_SWEEP")

        # Layer 2 Safety Gatekeeper: Anti-Trap Veto on Breakout/Breakdown
        strategy_name = hp_setup.get("strategy_name") or hp_setup.get("strategy") or ""
        strat_lower = strategy_name.lower()
        if side == "buy" and bull_trap and "breakout" in strat_lower:
            logger.warning(f"StrategyAgent VETO on {symbol} [BULL_TRAP_VETO]: Breakout long rejected due to active bull trap at resistance.")
            self._record_rejection(symbol, "Active Bull Trap detected at resistance. Buying breakout trap is strictly forbidden.", "BULL_TRAP_VETO")
            return None
        if side == "sell" and bear_trap and ("breakdown" in strat_lower or "breakout" in strat_lower):
            logger.warning(f"StrategyAgent VETO on {symbol} [BEAR_TRAP_VETO]: Breakdown short rejected due to active bear trap at support.")
            self._record_rejection(symbol, "Active Bear Trap detected at support. Shorting breakdown trap is strictly forbidden.", "BEAR_TRAP_VETO")
            return None

        liq_boost = 0
        if side == "buy":
            if bull_trap:
                liq_boost -= 20
                if "BULL TRAP" not in thesis:
                    thesis = f"⚠️ [BULL TRAP ACTIVE - AVOID LONGS] {thesis}"
            elif bear_trap or sweep_type == "BULLISH_SSL_SWEEP":
                if mss_confirmed or liq_structure == "SWEEP_MSS_CONFIRMED":
                    liq_boost += 12
                    if "SSL SWEEP" not in thesis and "BEAR TRAP" not in thesis:
                        thesis = f"💧 [BULLISH SSL SWEEP + MSS CONFIRMED] {thesis}"
                else:
                    liq_boost += 6
                    if "SSL SWEEP" not in thesis and "BEAR TRAP" not in thesis:
                        thesis = f"💧 [BULLISH SSL SWEEP] {thesis}"
            if nearest_bsl > entry:
                liq_boost += 3
            if liq_structure == "TESTING_BSL_LIQUIDITY":
                liq_boost -= 4
        elif side == "sell":
            if bear_trap:
                liq_boost -= 20
                if "BEAR TRAP" not in thesis:
                    thesis = f"⚠️ [BEAR TRAP ACTIVE - AVOID SHORTS] {thesis}"
            elif bull_trap or sweep_type == "BEARISH_BSL_SWEEP":
                if mss_confirmed or liq_structure == "SWEEP_MSS_CONFIRMED":
                    liq_boost += 12
                    if "BSL SWEEP" not in thesis and "BULL TRAP" not in thesis:
                        thesis = f"💧 [BEARISH BSL SWEEP + MSS CONFIRMED] {thesis}"
                else:
                    liq_boost += 6
                    if "BSL SWEEP" not in thesis and "BULL TRAP" not in thesis:
                        thesis = f"💧 [BEARISH BSL SWEEP] {thesis}"
            if nearest_ssl > 0 and nearest_ssl < entry:
                liq_boost += 3
            if liq_structure == "TESTING_SSL_LIQUIDITY":
                liq_boost -= 4

        # Category D: FVG Retest & Consequent Encroachment
        fvg_1h = analysis.get("fvg") or {}
        fvg_15m = macro_15m.get("fvg") if macro_15m else {}
        fvg_data = fvg_15m if (fvg_15m and fvg_15m.get("retest_active")) else fvg_1h

        retest_type = fvg_data.get("retest_type", "NONE")
        ce_tested = fvg_data.get("ce_tested", False)
        wick_rejection = fvg_data.get("wick_rejection", False)
        nearest_bull_fvg = fvg_data.get("nearest_bullish_fvg")
        nearest_bear_fvg = fvg_data.get("nearest_bearish_fvg")
        bull_dist = fvg_data.get("bullish_fvg_distance_pct")
        bear_dist = fvg_data.get("bearish_fvg_distance_pct")

        fvg_boost = 0
        if side == "buy":
            if retest_type == "BULLISH_FVG_RETEST":
                if ce_tested and wick_rejection:
                    fvg_boost += 10
                    if "BULLISH FVG CE RETEST" not in thesis:
                        thesis = f"🔥 [BULLISH FVG CE RETEST + WICK REJECTION] {thesis}"
                elif ce_tested:
                    fvg_boost += 8
                    if "BULLISH FVG CE RETEST" not in thesis:
                        thesis = f"🔥 [BULLISH FVG CE RETEST] {thesis}"
                else:
                    fvg_boost += 5
                    if "BULLISH FVG BOUNDARY RETEST" not in thesis:
                        thesis = f"🔥 [BULLISH FVG BOUNDARY RETEST] {thesis}"
            if nearest_bear_fvg and bear_dist is not None and bear_dist <= 0.35:
                fvg_boost -= 6
                if "OVERHEAD BEARISH FVG" not in thesis:
                    thesis = f"⚠️ [OVERHEAD BEARISH FVG SUPPLY NEARBY] {thesis}"
        elif side == "sell":
            if retest_type == "BEARISH_FVG_RETEST":
                if ce_tested and wick_rejection:
                    fvg_boost += 10
                    if "BEARISH FVG CE RETEST" not in thesis:
                        thesis = f"🔥 [BEARISH FVG CE RETEST + WICK REJECTION] {thesis}"
                elif ce_tested:
                    fvg_boost += 8
                    if "BEARISH FVG CE RETEST" not in thesis:
                        thesis = f"🔥 [BEARISH FVG CE RETEST] {thesis}"
                else:
                    fvg_boost += 5
                    if "BEARISH FVG BOUNDARY RETEST" not in thesis:
                        thesis = f"🔥 [BEARISH FVG BOUNDARY RETEST] {thesis}"
            if nearest_bull_fvg and bull_dist is not None and bull_dist <= 0.35:
                fvg_boost -= 6
                if "SUPPORT BULLISH FVG" not in thesis:
                    thesis = f"⚠️ [SUPPORT BULLISH FVG DEMAND NEARBY] {thesis}"

        # Category D2: Institutional Order Block (OB) Retest & Supply/Demand Confluence
        ob_1h = analysis.get("order_blocks") or {}
        ob_15m = (macro_15m.get("order_blocks") if macro_15m else {}) or {}
        ob_data = ob_15m if (ob_15m and ob_15m.get("retest_active")) else ob_1h
        ob_retest_type = ob_data.get("retest_type", "NONE")
        ob_wick_rej = bool(ob_data.get("wick_rejection", False))
        nearest_bull_ob = ob_data.get("nearest_bullish_ob")
        nearest_bear_ob = ob_data.get("nearest_bearish_ob")
        bull_ob_dist = ob_data.get("bullish_ob_distance_pct")
        bear_ob_dist = ob_data.get("bearish_ob_distance_pct")
        ob_boost = 0
        if side == "buy":
            if ob_retest_type == "BULLISH_OB_RETEST":
                ob_boost += 10 if ob_wick_rej else 7
                if "BULLISH OB" not in thesis:
                    thesis = f"🧱 [BULLISH ORDER BLOCK RETEST] {thesis}"
            if nearest_bear_ob and bear_ob_dist is not None and bear_ob_dist <= 0.35:
                ob_boost -= 6
        else:
            if ob_retest_type == "BEARISH_OB_RETEST":
                ob_boost += 10 if ob_wick_rej else 7
                if "BEARISH OB" not in thesis:
                    thesis = f"🧱 [BEARISH ORDER BLOCK RETEST] {thesis}"
            if nearest_bull_ob and bull_ob_dist is not None and bull_ob_dist <= 0.35:
                ob_boost -= 6

        # Category D3: Area of Interest (AOI) Confluence Zone Retest
        aoi_1h = analysis.get("area_of_interest") or {}
        aoi_15m = (macro_15m.get("area_of_interest") if macro_15m else {}) or {}
        aoi_data = aoi_15m if (aoi_15m and aoi_15m.get("retest_active")) else aoi_1h
        aoi_retest_type = aoi_data.get("retest_type", "NONE")
        nearest_dem_aoi = aoi_data.get("nearest_demand_aoi")
        nearest_sup_aoi = aoi_data.get("nearest_supply_aoi")
        dem_aoi_dist = aoi_data.get("demand_distance_pct")
        sup_aoi_dist = aoi_data.get("supply_distance_pct")
        aoi_boost = 0
        if side == "buy":
            if aoi_retest_type == "BULLISH_AOI_RETEST":
                aoi_boost += 8
                if "DEMAND AOI" not in thesis:
                    thesis = f"📍 [DEMAND AOI RETEST] {thesis}"
            elif dem_aoi_dist is not None and dem_aoi_dist <= 0.35:
                aoi_boost += 4
            if sup_aoi_dist is not None and sup_aoi_dist <= 0.25:
                aoi_boost -= 5
        else:
            if aoi_retest_type == "BEARISH_AOI_RETEST":
                aoi_boost += 8
                if "SUPPLY AOI" not in thesis:
                    thesis = f"📍 [SUPPLY AOI RETEST] {thesis}"
            elif sup_aoi_dist is not None and sup_aoi_dist <= 0.35:
                aoi_boost += 4
            if dem_aoi_dist is not None and dem_aoi_dist <= 0.25:
                aoi_boost -= 5

        # Category D4: Consolidation Box Theory Breakout / Bounce / Rejection Confluence
        box_1h = analysis.get("box_theory") or {}
        box_15m = (macro_15m.get("box_theory") if macro_15m else {}) or {}
        box_data = box_15m if (box_15m and box_15m.get("box_detected")) else box_1h
        box_state = box_data.get("box_state", "NONE")
        box_boost = 0
        if box_data.get("box_detected"):
            if side == "buy":
                if box_state == "BULLISH_BOX_BREAKOUT":
                    box_boost += 9
                    if "BOX BREAKOUT" not in thesis:
                        thesis = f"📦 [BULLISH BOX BREAKOUT] {thesis}"
                elif box_state == "BOX_BOTTOM_BOUNCE":
                    box_boost += 6
                    if "BOX BOUNCE" not in thesis:
                        thesis = f"📦 [BOX BOTTOM BOUNCE] {thesis}"
                elif box_state == "BOX_TOP_REJECTION":
                    box_boost -= 5
            else:
                if box_state == "BEARISH_BOX_BREAKDOWN":
                    box_boost += 9
                    if "BOX BREAKDOWN" not in thesis:
                        thesis = f"📦 [BEARISH BOX BREAKDOWN] {thesis}"
                elif box_state == "BOX_TOP_REJECTION":
                    box_boost += 6
                    if "BOX REJECTION" not in thesis:
                        thesis = f"📦 [BOX TOP REJECTION] {thesis}"
                elif box_state == "BOX_BOTTOM_BOUNCE":
                    box_boost -= 5

        # Category D5: Candlestick Footprint & Order-Flow Anatomy Confluence
        fp_1h = analysis.get("candlestick_footprints") or {}
        fp_15m = (macro_15m.get("candlestick_footprints") if macro_15m else {}) or {}
        fp_data = fp_15m if (fp_15m and fp_15m.get("signal", "NEUTRAL") != "NEUTRAL") else (fp_15m or fp_1h)
        fp_signal = fp_data.get("signal", "NEUTRAL")
        fp_bias = fp_data.get("bias", "NEUTRAL")
        fp_delta = float(fp_data.get("delta_pct") or 0.0)
        fp_delta_3b = float(fp_data.get("delta_3bar_pct") or 0.0)
        fp_vol_ratio = float(fp_data.get("vol_ratio") or 1.0)
        fp_boost = 0
        if side == "buy":
            if fp_signal in ("BULLISH_ABSORPTION", "BULLISH_TRAPPED_SELLERS"):
                fp_boost += 10
                if "FOOTPRINT" not in thesis:
                    thesis = f"👣 [FOOTPRINT {fp_signal}] {thesis}"
            elif fp_signal == "BULLISH_IMBALANCE" or (fp_bias == "BULLISH" and fp_delta_3b >= 15.0):
                fp_boost += 6
            elif fp_signal in ("BEARISH_ABSORPTION", "BEARISH_TRAPPED_BUYERS"):
                fp_boost -= 8
            elif fp_delta <= -25.0 and fp_delta_3b <= -15.0:
                fp_boost -= 6
        else:
            if fp_signal in ("BEARISH_ABSORPTION", "BEARISH_TRAPPED_BUYERS"):
                fp_boost += 10
                if "FOOTPRINT" not in thesis:
                    thesis = f"👣 [FOOTPRINT {fp_signal}] {thesis}"
            elif fp_signal == "BEARISH_IMBALANCE" or (fp_bias == "BEARISH" and fp_delta_3b <= -15.0):
                fp_boost += 6
            elif fp_signal in ("BULLISH_ABSORPTION", "BULLISH_TRAPPED_SELLERS"):
                fp_boost -= 8
            elif fp_delta >= 25.0 and fp_delta_3b >= 15.0:
                fp_boost -= 6
        if not is_reversal_trade and fp_vol_ratio < 0.65:
            fp_boost -= 5

        # Category D6: Session Liquidity Killzone Score Boost (London / NY high-liquidity hours, non-blocking)
        from datetime import datetime, timezone
        utc_hour = datetime.now(timezone.utc).hour
        if 7 <= utc_hour < 10:
            session_name = "LONDON_KILLZONE"
            session_boost = 4
        elif 12 <= utc_hour < 16:
            session_name = "NY_OVERLAP_KILLZONE"
            session_boost = 4
        else:
            session_name = "OFF_PEAK_24_7"
            session_boost = 0
        if session_boost > 0 and "KILLZONE" not in thesis:
            thesis = f"🕒 [{session_name}] {thesis}"

        # Category E: 5M Entry Trigger, ATR Stop & VWAP Momentum
        atr_boost = 0
        if 0.70 <= atr_multiple <= 1.50:
            atr_boost += 4
            if "OPTIMAL" not in thesis:
                thesis = f"🛡️ [OPTIMAL {atr_multiple:.1f}x ATR STOP] {thesis}"
        elif atr_multiple < 0.50:
            atr_boost -= 4

        vwap_val = float(analysis.get("vwap") or 0.0)
        vwap_info = analysis.get("vwap_analysis") or {}
        v_stance = vwap_info.get("stance", "AT_VWAP" if (vwap_val > 0 and abs(current_price - vwap_val)/vwap_val <= 0.002) else ("ABOVE_VWAP" if current_price > vwap_val else "BELOW_VWAP"))
        v_band = vwap_info.get("band_location", "FAIR_VALUE_CORE")
        v_slope = vwap_info.get("slope", "FLAT")

        vwap_boost = 0
        if vwap_val > 0:
            if side == "buy":
                if v_stance in ("ABOVE_VWAP", "AT_VWAP"):
                    vwap_boost += 5
                else:
                    vwap_boost -= 5

                if v_band in ("FAIR_VALUE_CORE", "DISCOUNT_BAND") and v_slope == "RISING_BULLISH":
                    vwap_boost += 4
                    if "VWAP" not in thesis:
                        thesis = f"💎 [INSTITUTIONAL VWAP ACCUMULATION] {thesis}"
                elif v_band == "OVERBOUGHT_EXTENSION":
                    vwap_boost -= 8
            elif side == "sell":
                if v_stance in ("BELOW_VWAP", "AT_VWAP"):
                    vwap_boost += 5
                else:
                    vwap_boost -= 5

                if v_band in ("FAIR_VALUE_CORE", "PREMIUM_BAND") and v_slope == "FALLING_BEARISH":
                    vwap_boost += 4
                    if "VWAP" not in thesis:
                        thesis = f"💎 [INSTITUTIONAL VWAP DISTRIBUTION] {thesis}"
                elif v_band == "OVERSOLD_CAPITULATION":
                    vwap_boost -= 8

        macd_1h = analysis.get("macd") or {}
        macd_15m = macro_15m.get("macd") if macro_15m else macd_1h
        m15_cross = macd_15m.get("crossover", "NONE") if macd_15m else "NONE"
        m15_phase = macd_15m.get("momentum_phase", "NEUTRAL") if macd_15m else "NEUTRAL"
        m15_hist = float(macd_15m.get("histogram") or 0.0) if macd_15m else 0.0

        macd_boost = 0
        if side == "buy":
            if m15_cross in ("BULLISH_CROSS", "BULLISH_ALIGNED") or m15_phase == "BULLISH_EXPANSION":
                macd_boost += 6
                if "MACD" not in thesis:
                    thesis = f"📈 [MACD BULLISH MOMENTUM] {thesis}"
            elif m15_hist > 0 or (macd_1h and "BULLISH" in macd_1h.get("bias", "")):
                macd_boost += 3
            elif m15_phase == "BEARISH_EXPANSION" and m15_hist < 0:
                macd_boost -= 6
        elif side == "sell":
            if m15_cross in ("BEARISH_CROSS", "BEARISH_ALIGNED") or m15_phase == "BEARISH_EXPANSION":
                macd_boost += 6
                if "MACD" not in thesis:
                    thesis = f"📉 [MACD BEARISH MOMENTUM] {thesis}"
            elif m15_hist < 0 or (macd_1h and "BEARISH" in macd_1h.get("bias", "")):
                macd_boost += 3
            elif m15_phase == "BULLISH_EXPANSION" and m15_hist > 0:
                macd_boost -= 6

        # Category F: Volume & Order Flow Confirmation
        vp_1h = analysis.get("volume_profile") or {}
        cvd_1h = analysis.get("cvd") or {}
        obi_1h = analysis.get("order_book_imbalance") or {}
        vp_15m = macro_15m.get("volume_profile") if macro_15m else {}
        cvd_15m = macro_15m.get("cvd") if macro_15m else {}
        obi_15m = macro_15m.get("order_book_imbalance") if macro_15m else {}

        active_vp = vp_15m if (vp_15m and vp_15m.get("poc", 0) > 0) else vp_1h
        active_cvd = cvd_15m if (cvd_15m and cvd_15m.get("current_cvd", 0) != 0) else cvd_1h
        active_obi = obi_15m if (obi_15m and obi_15m.get("obi_ratio", 0) != 0) else obi_1h

        cvd_div = active_cvd.get("divergence", "NONE")
        cvd_trend = active_cvd.get("cvd_trend", "FLAT_NEUTRAL")
        obi_status = active_obi.get("imbalance_status", "BALANCED_ORDER_BOOK")
        obi_ratio = float(active_obi.get("obi_ratio") or 0.0)

        order_flow_boost = 0
        if side == "buy":
            if cvd_div == "BULLISH_ABSORPTION_DIV":
                order_flow_boost += 10
                if "ABSORPTION" not in thesis:
                    thesis = f"🌊 [BULLISH CVD ABSORPTION DIVERGENCE] {thesis}"
            elif cvd_trend == "RISING_ACCUMULATION":
                order_flow_boost += 5
                if "CVD" not in thesis:
                    thesis = f"📈 [CVD ACCUMULATION DELTA] {thesis}"
            elif cvd_div == "BEARISH_EXHAUSTION_DIV":
                order_flow_boost -= 8
                if "CVD" not in thesis:
                    thesis = f"⚠️ [BEARISH CVD DIVERGENCE WARNING] {thesis}"

            if obi_status == "HEAVY_BID_IMBALANCE" or obi_ratio >= 0.25:
                order_flow_boost += 6
                if "BID" not in thesis:
                    thesis = f"🧱 [HEAVY BID BOOK SUPPORT (OBI {obi_ratio:+.2f})] {thesis}"
            elif obi_status == "HEAVY_ASK_IMBALANCE" or obi_ratio <= -0.25:
                order_flow_boost -= 7
                if "ASK" not in thesis:
                    thesis = f"⚠️ [HEAVY ASK WALL RESISTANCE (OBI {obi_ratio:+.2f})] {thesis}"
        elif side == "sell":
            if cvd_div == "BEARISH_EXHAUSTION_DIV":
                order_flow_boost += 10
                if "EXHAUSTION" not in thesis:
                    thesis = f"🌊 [BEARISH CVD EXHAUSTION DIVERGENCE] {thesis}"
            elif cvd_trend == "FALLING_DISTRIBUTION":
                order_flow_boost += 5
                if "CVD" not in thesis:
                    thesis = f"📉 [CVD DISTRIBUTION DELTA] {thesis}"
            elif cvd_div == "BULLISH_ABSORPTION_DIV":
                order_flow_boost -= 8
                if "CVD" not in thesis:
                    thesis = f"⚠️ [BULLISH CVD DIVERGENCE WARNING] {thesis}"

            if obi_status == "HEAVY_ASK_IMBALANCE" or obi_ratio <= -0.25:
                order_flow_boost += 6
                if "ASK" not in thesis:
                    thesis = f"🧱 [HEAVY ASK BOOK RESISTANCE (OBI {obi_ratio:+.2f})] {thesis}"
            elif obi_status == "HEAVY_BID_IMBALANCE" or obi_ratio >= 0.25:
                order_flow_boost -= 7
                if "BID" not in thesis:
                    thesis = f"⚠️ [HEAVY BID WALL SUPPORT (OBI {obi_ratio:+.2f})] {thesis}"

        # Adaptive Learning Check
        raw_strat = hp_setup.get("strategy") or hp_setup.get("strategy_name") or hp_setup.get("strategy_label") or f"Institutional_SMC_{priority_tag}_{side.upper()}"
        macro_4h = analysis.get("macro_4h") or {}
        macro_daily = analysis.get("macro_daily") or {}
        macro_weekly = analysis.get("macro_weekly") or {}
        macro_monthly = analysis.get("macro_monthly") or {}

        confluence_summary = {
            "macro_4h": macro_4h.get("regime", "NEUTRAL"),
            "macro_daily": macro_daily.get("regime", "NEUTRAL")
        }
        pat_check = self.adaptive_learner.get_pattern_adjustment(
            symbol=symbol,
            side=side,
            strategy=raw_strat,
            confluence=confluence_summary
        )

        if not pat_check.get("can_trade", True):
            reason = f"Pattern blacklisted by adaptive learning: {pat_check.get('reason')}"
            self._record_rejection(symbol, reason, "ADAPTIVE_LEARNING_VETO")
            return None

        pat_adj = pat_check.get("score_adjustment", 0)

        # Compute Total Confluence Score
        if has_hp and hp_setup.get("score"):
            base_score = int(hp_setup["score"])
            total_normalized_score = (
                base_score + (10 if is_primary else 0) +
                atr_boost + vwap_boost + macd_boost +
                liq_boost + fvg_boost + ob_boost + aoi_boost + box_boost + fp_boost + session_boost + order_flow_boost + pat_adj
            )
        else:
            total_normalized_score = (
                score_1h + score_15m +
                liq_boost + fvg_boost + ob_boost + aoi_boost + box_boost + fp_boost + session_boost +
                (atr_boost + vwap_boost + macd_boost) +
                order_flow_boost + (10 if is_primary else 0) + pat_adj
            )
        raw_score = total_normalized_score
        total_normalized_score = confluence_score(raw_score)

        if pat_adj > 0 and "REINFORCED" not in thesis:
            thesis = f"⚡ [REINFORCED PATTERN +{pat_adj}pts] {thesis}"
        elif pat_adj < 0 and "PENALIZED" not in thesis:
            thesis = f"⚠️ [PENALIZED PATTERN {pat_adj}pts] {thesis}"

        # Hard Veto H: Minimum Confluence Score Floor
        # - Counter-trend reversals require sure-shot >= 82/100 + trap-free check
        # - Trend-aligned slow-grind small trades allow 5-pt lower floor on primary assets
        min_score = cfg["min_confluence_score"]
        if is_reversal_trade and ((side == "buy" and bull_conflict) or (side == "sell" and bear_conflict)):
            min_score = max(min_score, 82)
        elif not is_reversal_trade and is_slow_grind:
            min_score = max(74 if is_primary else 78, min_score - 5)
        try:
            from multiagent_team.exposure_coach import POSTURE_STATE_FILE
            if os.path.exists(POSTURE_STATE_FILE):
                with open(POSTURE_STATE_FILE, "r", encoding="utf-8") as pf:
                    pdata = json.load(pf)
                    if pdata.get("posture") == "RECOVERY_POSTURE":
                        min_score = max(min_score, 83)
        except Exception:
            logger.exception("Failed to load exposure coach posture state; proceeding with default min_score")
        profile = None
        if symbol in ("BTCUSD", "ETHUSD"):
            profile = regular_profile(raw_strat, side, smc_15m, retest_type,
                                      ssl_sweep_mss if side == "buy" else bsl_sweep_mss,
                                      is_reversal_trade)
            min_score = max(min_score, REGULAR_FLOORS[profile])
        # The upper tier is compressed for display only.
        if not math.isfinite(raw_score) or raw_score < min_score:
            reason = f"{profile or priority_tag} confluence {raw_score:g} points below {min_score} required."
            self._record_rejection(symbol, reason, "CONFLUENCE_SCORE_VETO", {"score": total_normalized_score, "raw_score": raw_score, "profile": profile, "min_required": min_score})
            return None

        # Build Partial Targets (Easily achievable TP1 @ 1.0R, Runner TP2 @ planned R:R)
        tp1_price = round(entry + (1.00 * stop_distance), 4) if side == "buy" else round(entry - (1.00 * stop_distance), 4)
        partial_targets = [
            {"target_price": tp1_price, "portion_pct": 50, "label": "TP1_SCALE_OUT_LOCK_BREAKEVEN"},
            {"target_price": tp, "portion_pct": 50, "label": "TP2_RUNNER_OPPOSING_LIQUIDITY"}
        ]

        now_ts = time.time()
        expires_at = now_ts + 3600.0  # 60 minute validity horizon
        formatted_thesis = f"🌟 [PRIMARY FOCUS ASSET] {thesis}" if is_primary else f"⚪ [SECONDARY ASSET] {thesis}"

        confluence_breakdown = {
            "macro_1h_score": score_1h,
            "market_structure_15m_score": score_15m,
            "liquidity_event_score": liq_boost,
            "fvg_retracement_score": fvg_boost,
            "entry_trigger_5m_score": atr_boost + vwap_boost + macd_boost,
            "volume_order_flow_score": order_flow_boost,
            "adaptive_learning_adjustment": pat_adj,
            "raw_score": raw_score,
            "total_score": total_normalized_score
        }

        # Clear any prior rejection upon successful approval
        self.last_rejections.pop(symbol, None)

        return {
            "symbol": symbol,
            "strategy_name": f"{raw_strat}_{total_normalized_score}pts",
            "strategy_id": raw_strat,
            "regular_profile": profile,
            "regular_floor": min_score,
            "pattern_key": pat_check.get("pattern_key"),
            "regime": analysis.get("regime"),
            "is_high_volatility": analysis.get("volatility_state") == "HIGH_VOLATILITY",
            "side": side,
            "direction": side,
            "setup_type": structure_type if structure_type != "NORMAL" else ("SWEEP_REVERSAL" if "SWEEP" in sweep_type else "TREND_PULLBACK"),
            "timeframe": "15m",
            "entry_price": entry,
            "stop_loss_price": sl,
            "stop_loss": sl,
            "take_profit_price": tp,
            "take_profit": tp,
            "partial_targets": partial_targets,
            "stop_distance_pct": round((stop_distance / entry) * 100, 2),
            "planned_rr_ratio": round(planned_rr, 2),
            "planned_risk_reward": round(planned_rr, 2),
            "score": total_normalized_score,
            "confidence_score": total_normalized_score,
            "confluence_breakdown": confluence_breakdown,
            "market_regime": macro_1h_ctx["regime"],
            "liquidity_level": smc_15m["recent_swing_low"] if side == "buy" else smc_15m["recent_swing_high"],
            "fvg_details": {
                "retest_type": retest_type,
                "ce_tested": ce_tested,
                "wick_rejection": wick_rejection,
                "nearest_bullish_fvg": nearest_bull_fvg,
                "nearest_bearish_fvg": nearest_bear_fvg
            },
            "structure_confirmation": structure_type,
            "invalidation_reason": f"15m close beyond technical level (${sl:,.2f})",
            "signal_timestamp": analysis.get("signal_timestamp", now_ts),
            "data_timestamp": analysis.get("data_timestamp", now_ts),
            "signal_expiry": expires_at,
            "no_trade_reason": None,
            "is_primary": is_primary,
            "priority_tier": cfg["priority_tier"],
            "thesis": formatted_thesis,
            "expires_at": expires_at,
            "created_at": now_ts,
            "vwap": vwap_val,
            "spread_pct": spread_pct,
            "atr_14": atr_15m,
            "atr_stop_multiple": atr_multiple,
            "fvg_profile": {
                "retest_type": retest_type,
                "ce_tested": ce_tested,
                "wick_rejection": wick_rejection,
                "active_bullish_count": fvg_data.get("active_bullish_count", 0),
                "active_bearish_count": fvg_data.get("active_bearish_count", 0),
                "nearest_bullish_fvg": nearest_bull_fvg,
                "nearest_bearish_fvg": nearest_bear_fvg,
                "active_retest_fvg": fvg_data.get("active_retest_fvg")
            },
            "order_flow_profile": {
                "volume_profile": {
                    "poc": float(active_vp.get("poc") or 0.0),
                    "vah": float(active_vp.get("vah") or 0.0),
                    "val": float(active_vp.get("val") or 0.0),
                    "stance": active_vp.get("stance", "INSIDE_VA")
                },
                "cvd": {
                    "current_cvd": active_cvd.get("current_cvd", 0.0),
                    "cvd_trend": cvd_trend,
                    "divergence": cvd_div,
                    "cvd_slope": active_cvd.get("cvd_slope", 0.0)
                },
                "order_book_imbalance": {
                    "obi_ratio": obi_ratio,
                    "imbalance_status": obi_status,
                    "depth_ratio": active_obi.get("depth_ratio", 1.0),
                    "bid_depth": active_obi.get("bid_depth", 0.0),
                    "ask_depth": active_obi.get("ask_depth", 0.0),
                    "bid_wall_detected": active_obi.get("bid_wall_detected", False),
                    "bid_wall_price": active_obi.get("bid_wall_price"),
                    "ask_wall_detected": active_obi.get("ask_wall_detected", False),
                    "ask_wall_price": active_obi.get("ask_wall_price")
                }
            },
            "confluence": {
                "execution_15m": f"{macro_15m.get('regime', 'NEUTRAL')} (RSI: {macro_15m.get('rsi_14', 'N/A')} | ATR: {macro_15m.get('atr_14', 'N/A')})",
                "monthly": f"{macro_monthly.get('regime', 'NEUTRAL')} (M-Open: ${macro_monthly.get('monthly_open', 'N/A')})",
                "weekly": f"{macro_weekly.get('regime', 'NEUTRAL')} (W-RSI: {macro_weekly.get('rsi_14', 'N/A')})",
                "daily": f"{macro_daily.get('regime', 'NEUTRAL')} (EMA21: ${macro_daily.get('ema_21', 'N/A')} | RSI: {macro_daily.get('rsi_14', 'N/A')})",
                "macro_4h": f"{macro_4h.get('regime', 'NEUTRAL')} (4H RSI: {macro_4h.get('rsi_14', 'N/A')})",
                "structure_detail": f"{liq.get('sweep_type', 'Structure Test')} | MSS: {'YES' if liq.get('mss_confirmed') else 'ALIGNED'}",
                "patterns_detail": f"Candle: {analysis.get('candlestick_pattern', 'Normal')} | Chart: {analysis.get('chart_pattern', 'Normal')} | Trendline: {analysis.get('trendline_direction', 'Aligned')}",
                "levels_detail": f"Support: ${analysis.get('support', 0):,.2f} | Resistance: ${analysis.get('resistance', 0):,.2f} | BSL: ${nearest_bsl:,.2f} | SSL: ${nearest_ssl:,.2f}",
                "volume_rsi": f"1H RSI: {analysis.get('rsi_14', 50.0)} | Vol: {'CONFIRMED' if liq.get('volume_confirmed') else 'NORMAL'}",
                "macd_detail": f"15m: {m15_cross} ({m15_phase}) | 1H: {macd_1h.get('bias', 'NEUTRAL')}",
                "vwap_detail": f"${vwap_val:,.2f} ({v_stance} | {v_band} | {v_slope})",
                "liquidity_detail": f"BSL: ${nearest_bsl:,.2f} | SSL: ${nearest_ssl:,.2f} | State: {liq_structure} | Spread: {spread_pct:.3f}%",
                "atr_detail": f"15m ATR: ${atr_15m:,.2f} | SL Multiple: {atr_multiple:.2f}x ATR",
                "fvg_detail": f"Retest: {retest_type} (CE: {'YES' if ce_tested else 'NO'} | Wick: {'YES' if wick_rejection else 'NO'})",
                "order_block_detail": f"OB: {ob_retest_type} (Wick: {'YES' if ob_wick_rej else 'NO'} | BullOBs: {ob_data.get('active_bullish_count', 0)} | BearOBs: {ob_data.get('active_bearish_count', 0)})",
                "area_of_interest_detail": aoi_data.get("narrative") or f"AOI: {aoi_retest_type}",
                "box_theory_detail": box_data.get("narrative") or f"Box: {box_state}",
                "footprint_detail": fp_data.get("narrative") or f"Footprint: {fp_signal} ({fp_bias})",
                "session_detail": f"{session_name} (+{session_boost}pts)" if session_boost > 0 else session_name,
                "order_flow_detail": f"VP POC: ${float(active_vp.get('poc') or 0):,.2f} | CVD: {cvd_trend} ({cvd_div}) | OBI: {obi_status} ({obi_ratio:+.2f})",
                "micro_1m_detail": (
                    f"{(analysis.get('macro_1m') or {}).get('fast_scalp_signal')} "
                    f"(Bias: {(analysis.get('macro_1m') or {}).get('bias')} | "
                    f"Vol: {float((analysis.get('macro_1m') or {}).get('volume_ratio') or 0):.2f}x)"
                    if (analysis.get("macro_1m") or {}).get("available")
                    and (analysis.get("macro_1m") or {}).get("fast_scalp_signal") != "NONE"
                    else (
                        f"{(analysis.get('macro_1m') or {}).get('bias', 'NEUTRAL')} "
                        f"(Vol: {float((analysis.get('macro_1m') or {}).get('volume_ratio') or 0):.2f}x)"
                        if (analysis.get("macro_1m") or {}).get("available")
                        else None
                    )
                ),
            },
            "micro_1m": analysis.get("macro_1m") or {"available": False, "bias": "NEUTRAL", "fast_scalp_signal": "NONE"},
            "order_block_profile": dict(ob_data,timeframe="15m" if ob_data is ob_15m else "1h"),
            "area_of_interest_profile": dict(aoi_data,timeframe="15m" if aoi_data is aoi_15m else "1h"),
            "box_theory_profile": box_data,
            "candlestick_footprints_profile": fp_data
        }

    def evaluate_demo_scalp(self, analysis, trade):
        """Check the actual SC29 detector, not the score of an unrelated 15m pattern."""
        from paper_scalp.worker import signal
        sym = trade["symbol"]
        setup = signal(sym,trade["signal_end"])
        if (not isinstance(setup,dict) or setup["sideways"]!=trade["sideways"]
                or (trade["side"],setup.get("kind"),setup.get("sign")) not in
                (("buy","regime_long",1),("sell","regime_short",-1))):
            return "SCALP_SIGNAL_CHANGED"
        if analysis.get("news_blocked"):
            return "NEWS_VETO"
        if float(analysis.get("spread_pct") or 0)>get_asset_config(sym)["max_spread_pct"]:
            return "SPREAD_VETO"
        liq = analysis.get("liquidity") or {}
        if trade["side"]=="buy" and (liq.get("bull_trap_detected") or liq.get("sweep_type")=="BEARISH_BSL_SWEEP"):
            return "BULL_TRAP_VETO"
        if trade["side"]=="sell" and (liq.get("bear_trap_detected") or liq.get("sweep_type")=="BULLISH_SSL_SWEEP"):
            return "BEAR_TRAP_VETO"
        check = self.adaptive_learner.get_pattern_adjustment(
            symbol=sym,side=trade["side"],strategy=trade["strategy_name"],
            confluence={k:(analysis.get(k) or {}).get("regime","NEUTRAL")
                        for k in ("macro_4h","macro_daily")})
        if not check.get("can_trade",True):
            return "ADAPTIVE_LEARNING_VETO"
        return None

    def find_best_candidates(self, scan_results: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Scan all symbols from RegimeAnalyst and return ranked list of qualified setups.
        Primary assets (BTC, ETH, XAU) are prioritized first, followed by planned R:R and score.
        """
        candidates = []
        symbols_data = scan_results.get("symbols_data", {})
        for sym, analysis in symbols_data.items():
            if not analysis.get("symbol"):
                analysis["symbol"] = sym
            setup = self.evaluate_setup(analysis)
            if setup:
                candidates.append(setup)

        # Rank by: Primary tier first, Sweep/Trap Reversal tier, then planned R:R, then score
        def _candidate_rank_key(s: Dict[str, Any]):
            is_primary = 1 if s.get("is_primary") else 0
            strat = str(s.get("strategy_name", "")).upper()
            is_reversal = 1 if ("SWEEP" in strat or "TRAP" in strat or "REVERSAL" in strat) else 0
            rr = s.get("planned_rr_ratio", 0.0)
            score = s.get("score", 0)
            return (is_primary, is_reversal, rr, score)

        candidates.sort(key=_candidate_rank_key, reverse=True)
        return candidates
