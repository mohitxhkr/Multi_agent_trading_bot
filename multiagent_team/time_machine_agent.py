"""
Agent 5: Time Machine Historical Simulation & Probability Engine.
Simulates candidate trade setups backwards through historical price data to calculate
empirical success rate, realized net expected value (EV), contract-specific friction,
Wilson score confidence intervals, rolling walk-forward out-of-sample validation,
intrabar event sequencing, and Profit Factor BEFORE any trade is submitted
to the Risk Gatekeeper or user for execution.

CRITICAL COMPLIANCE & FAIL-CLOSED MANDATE:
All synthetic fallbacks and fabricated backtest approvals are strictly prohibited.
If data is missing, corrupted, or sample sizes are insufficient, the agent fails closed
with INSUFFICIENT_DATA or INSUFFICIENT_SAMPLE.
"""

from typing import Dict, Any, List, Optional, Tuple
import os
import time
import math
import logging
import random
import bisect
from copy import copy
from src.trade_policy import MIN_NET_EV, MIN_PROFIT_FACTOR, execution_costs, trailing_levels, next_target

from src.delta_client import DeltaExchangeClient
from src.technical_analysis import (
    calculate_ema,
    calculate_rsi,
    calculate_macd,
    calculate_atr,
    detect_fair_value_gaps,
    analyze_liquidity_pools_and_sweeps
)
from multiagent_team.strategy_agent import (
    analyze_market_structure_bos_choch, confirmed_sweep, reversal_trap,
    analyze_1h_market_context,
    get_asset_config,
    detect_fractal_pivots
)

logger = logging.getLogger("time-machine-agent")


# =============================================================================
# STATISTICAL UTILITIES
# =============================================================================

# Research windows only. The production 90-day window is set independently.
PAPER_WINDOWS = {
    "BTCUSD": (30, 90, 180), "ETHUSD": (30, 90, 180),
    "SOLUSD": (30, 60, 120), "PAXGUSD": (60, 120, 180),
}


def replay_regime(closes, i):
    """Signed 14-bar efficiency using only closes through the signal."""
    move = closes[i] - closes[i - 14]
    path = sum(abs(closes[j] - closes[j - 1]) for j in range(i - 13, i + 1))
    if not path or abs(move) < 0.20 * path:
        return "RANGE"
    return "UP" if move > 0 else "DOWN"


class ReplayBracket:
    """Shared event order for historical matches and post-decision paper checks."""

    def __init__(self, entry, stop, target, volatile, reserve):
        self.entry, self.stop, self.target = entry, stop, target
        self.risk = abs(entry - stop)
        self.sign = 1 if entry > stop else -1
        self.volatile, self.reserve = volatile, reserve
        self.stage = 0
        self.ambiguous = False
        self.max_adverse = 0.0

    def step(self, op, high, low, close):
        """Only orders active at the open can fill. Apply trailing changes after close."""
        sign = self.sign
        adverse, favorable = (low, high) if sign > 0 else (high, low)
        self.max_adverse = max(self.max_adverse, sign * (self.entry - adverse) / self.entry)
        stop_hit = sign * (adverse - self.stop) <= 0
        target_hit = sign * (favorable - self.target) >= 0
        if stop_hit or target_hit:
            self.ambiguous = stop_hit and target_hit
            if stop_hit and sign * (op - self.target) < 0:
                return op if sign * (op - self.stop) < 0 else self.stop
            return self.target
        current_r = sign * (close - self.entry) / self.risk
        target = next_target(self.entry, self.risk, sign, close, self.stop, self.target)
        self.stage, lock, _ = trailing_levels(
            current_r, self.stage, self.entry, self.risk, self.volatile, self.reserve)
        if lock is not None:
            self.stop = sign * max(sign * self.stop, sign * self.entry + lock * self.risk)
        elif target is not None:
            self.target = target
        return None


def funding_cost(rates, interval, entered, last_open, opens, entry_index, sign, *, step_seconds=900):
    """Charge positions already open at settlement, before intrabar fills.

    Rates are percentage points. Approximate settlement notional with the
    candle open. An exit at the prior candle close precedes the next event.
    """
    cost = missing = events = 0
    for ts in range(entered - entered % interval + interval, last_open + 1, interval):
        events += 1
        rate = rates.get(ts)
        if rate is None:
            missing += 1
            continue
        price = opens[entry_index + (ts - entered) // step_seconds]
        cost += sign * rate / 100 * price / opens[entry_index]
    return cost, events, missing


def calculate_wilson_lower_bound(wins: int, n: int, confidence: float = 0.95) -> float:
    """
    Calculate the lower bound of the Wilson Score Confidence Interval.
    Prevents trusting small sample flukes (e.g. 2 wins out of 2 trades).
    """
    if n <= 0:
        return 0.0
    p = wins / n
    z = 1.96 if confidence >= 0.95 else 1.645
    denominator = 1.0 + (z ** 2) / n
    centre_adjusted = p + (z ** 2) / (2.0 * n)
    spread = z * math.sqrt(max(0.0, (p * (1.0 - p) + (z ** 2) / (4.0 * n)) / n))
    lower_bound = (centre_adjusted - spread) / denominator
    return round(max(0.0, lower_bound) * 100.0, 1)


def bootstrap_mean_confidence_interval(
    values: List[float],
    n_resamples: int = 1000,
    confidence_level: float = 0.95,
    seed: int = 42,
    block_size: int = 1
) -> Tuple[float, float]:
    """
    Compute empirical non-parametric bootstrap confidence interval for net expectancy.
    """
    if not values:
        return 0.0, 0.0
    if len(values) < 4:
        m = sum(values) / len(values)
        return round(m, 2), round(m, 2)

    rng = random.Random(seed)
    n = len(values)
    means: List[float] = []

    # Circular blocks retain some local dependence between adjacent trades.
    block = max(1, min(n, block_size))
    whole, tail = divmod(n, block)
    doubled = values + values
    sums = [sum(doubled[i:i + block]) for i in range(n)]
    for _ in range(n_resamples):
        total = sum(rng.choice(sums) for _ in range(whole))
        if tail:
            start = rng.randrange(n)
            total += sum(doubled[start:start + tail])
        means.append(total / n)

    means.sort()
    lower_idx = int(((1.0 - confidence_level) / 2.0) * n_resamples)
    upper_idx = int((1.0 - (1.0 - confidence_level) / 2.0) * n_resamples)
    upper_idx = min(upper_idx, n_resamples - 1)

    return means[lower_idx], means[upper_idx]


# =============================================================================
# DATA INTEGRITY & SANITY VALIDATION
# =============================================================================

def validate_candle_data(
    candles: Optional[Dict[str, Any]],
    min_bars: int = 60, interval: Optional[int] = 900
) -> Tuple[bool, str, Dict[str, List[float]]]:
    """
    Validate historical OHLCV data for consistency, monotonicity, and completeness.
    Enforces strict data quality checks:
    - Lists present and have identical lengths
    - Length >= min_bars
    - Prices > 0
    - High >= max(Open, Close) and Low <= min(Open, Close)
    - High >= Low
    - Timestamps monotonic (if present)
    """
    if not candles or not isinstance(candles, dict):
        return False, "Candle payload is null or not a dictionary.", {}

    closes = candles.get("c") or []
    highs = candles.get("h") or []
    lows = candles.get("l") or []
    opens = candles.get("o") or []
    volumes = candles.get("v") or []
    timestamps = candles.get("t") or []

    n = len(closes)
    if n < min_bars:
        return False, f"Insufficient candles: {n} available, {min_bars} required.", {}

    if not (len(highs) == n and len(lows) == n and len(opens) == n):
        return False, f"Mismatched OHLC list lengths (c={n}, h={len(highs)}, l={len(lows)}, o={len(opens)}).", {}

    if (timestamps and len(timestamps) != n) or len(volumes) != n:
        return False, "Mismatched timestamps or volumes.", {}

    c_clean: List[float] = []
    h_clean: List[float] = []
    l_clean: List[float] = []
    o_clean: List[float] = []
    v_clean: List[float] = []
    t_clean: List[int] = []

    for i in range(n):
        try:
            ci = float(closes[i])
            hi = float(highs[i])
            li = float(lows[i])
            oi = float(opens[i])
            vi = float(volumes[i])
            ti = int(timestamps[i]) if i < len(timestamps) and timestamps[i] is not None else 0
        except (ValueError, TypeError, OverflowError):
            return False, f"Non-numeric price or volume encountered at index {i}.", {}

        if not all(math.isfinite(x) for x in (ci, hi, li, oi, vi)) or vi < 0 or (timestamps and ti <= 0):
            return False, f"Invalid OHLCV or timestamp at index {i}.", {}
        if ci <= 0 or hi <= 0 or li <= 0 or oi <= 0:
            return False, f"Non-positive price encountered at index {i} (c={ci}, h={hi}, l={li}, o={oi}).", {}

        if hi < li:
            return False, f"Corrupted bar at index {i}: High ({hi}) < Low ({li}).", {}

        # Allow epsilon tolerance (1e-5) for floating point precision
        if hi < max(oi, ci) - 1e-4 or li > min(oi, ci) + 1e-4:
            return False, f"Inconsistent OHLC bar at index {i} (o={oi}, h={hi}, l={li}, c={ci}).", {}

        c_clean.append(ci)
        h_clean.append(hi)
        l_clean.append(li)
        o_clean.append(oi)
        v_clean.append(max(0.0, vi))
        if ti > 0:
            t_clean.append(ti)

    # Monotonicity check on timestamps if provided
    if len(t_clean) == n and n > 1:
        for i in range(1, n):
            if t_clean[i] <= t_clean[i - 1]:
                return False, f"Non-monotonic timestamps detected at index {i} ({t_clean[i-1]} -> {t_clean[i]}).", {}

        if interval and any(b - a != interval for a, b in zip(t_clean, t_clean[1:])):
            return False, "Gap in historical candles.", {}

    clean_dict: Dict[str, Any] = {
        "c": c_clean,
        "h": h_clean,
        "l": l_clean,
        "o": o_clean,
        "v": v_clean,
        "t": t_clean if len(t_clean) == n else []
    }
    return True, "Data validation passed.", clean_dict


# =============================================================================
# SESSION-ANCHORED VWAP
# =============================================================================

def calculate_session_anchored_vwap(
    opens: List[float],
    highs: List[float],
    lows: List[float],
    closes: List[float],
    volumes: List[float],
    timestamps: Optional[List[int]] = None,
    bars_per_session: int = 96
) -> List[float]:
    """
    Calculate intraday VWAP with daily session reset (UTC 00:00).
    If unix timestamps are provided, resets when calendar date changes (ts // 86400).
    If timestamps are absent, resets every 96 15m bars (24 hours).
    Strictly zero lookahead: bar i only uses data from session start up to i.
    """
    total = len(closes)
    vwap_series: List[float] = []
    cum_pv = 0.0
    cum_vol = 0.0
    prev_day = -1

    for i in range(total):
        typ_price = (highs[i] + lows[i] + closes[i]) / 3.0
        vol = float(volumes[i]) if i < len(volumes) and volumes[i] > 0 else 0.0

        # Check for daily session reset
        reset = False
        if timestamps and i < len(timestamps) and timestamps[i] > 0:
            day = timestamps[i] // 86400
            if day != prev_day and prev_day != -1:
                reset = True
            prev_day = day
        elif i > 0 and (i % bars_per_session == 0):
            reset = True

        if reset:
            cum_pv = 0.0
            cum_vol = 0.0

        cum_pv += typ_price * vol
        cum_vol += vol
        vwap_series.append(cum_pv / cum_vol if cum_vol > 0 else closes[i])

    return vwap_series


# =============================================================================
# MULTI-TIMEFRAME ALIGNMENT (ZERO LOOKAHEAD)
# =============================================================================

def align_htf_1h_to_15m(
    candles_15m: Dict[str, Any],
    candles_1h: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """
    Chronologically join 1H context onto 15m bars.
    Strictly prevents future 1H candle access: at 15m bar i, only the last
    fully closed 1H candle is made available.
    """
    closes = candles_15m["c"]
    times = candles_15m.get("t") or [i * 900 for i in range(len(closes))]
    # Always prepare 15m-aggregated 1H fallback for any pre-feed or gapped timestamps
    agg_indices = [i for i in range(3, len(times)) if (times[i] + 900) % 3600 == 0
                   and times[i] - times[i - 3] == 2700]
    agg_prices = [closes[i] for i in agg_indices]
    agg_ends = [times[i] + 900 for i in agg_indices]
    agg_ema, agg_rsi = calculate_ema(agg_prices, 21), calculate_rsi(agg_prices, 14)

    valid, _, hourly = validate_candle_data(candles_1h, min_bars=2, interval=3600)
    if valid and bool(hourly["t"]) == bool(candles_15m.get("t")):
        prices = hourly["c"]
        ends = [t + 3600 for t in hourly["t"]] or [(i + 1) * 3600 for i in range(len(prices))]
        source = "aligned_1h_feed"
    else:
        prices = agg_prices
        ends = agg_ends
        source = "aggregated_15m"
    ema, rsi = calculate_ema(prices, 21), calculate_rsi(prices, 14)
    aligned = {"h1_closes": [], "h1_ema21": [], "h1_rsi": [], "source": source}
    for t in times:
        idx = bisect.bisect_right(ends, t + 900) - 1
        if idx >= 0 and t + 900 - ends[idx] >= 3600:
            idx = -1
        if idx >= 0:
            h1_c_val = prices[idx]
            h1_e_val = ema[idx] if idx >= 20 else None
            h1_r_val = rsi[idx] if idx >= 14 else None
            if source == "aligned_1h_feed" and agg_ends and (h1_e_val is None or h1_r_val is None):
                a_idx = bisect.bisect_right(agg_ends, t + 900) - 1
                if a_idx >= 0 and t + 900 - agg_ends[a_idx] < 3600:
                    if h1_e_val is None and a_idx >= 20:
                        h1_e_val = agg_ema[a_idx]
                    if h1_r_val is None and a_idx >= 14:
                        h1_r_val = agg_rsi[a_idx]
            aligned["h1_closes"].append(h1_c_val)
            aligned["h1_ema21"].append(h1_e_val)
            aligned["h1_rsi"].append(h1_r_val)
        elif source == "aligned_1h_feed" and agg_ends:
            a_idx = bisect.bisect_right(agg_ends, t + 900) - 1
            if a_idx >= 0 and t + 900 - agg_ends[a_idx] >= 3600:
                a_idx = -1
            aligned["h1_closes"].append(agg_prices[a_idx] if a_idx >= 0 else None)
            aligned["h1_ema21"].append(agg_ema[a_idx] if a_idx >= 20 else None)
            aligned["h1_rsi"].append(agg_rsi[a_idx] if a_idx >= 14 else None)
        else:
            aligned["h1_closes"].append(None)
            aligned["h1_ema21"].append(None)
            aligned["h1_rsi"].append(None)
    return aligned


# =============================================================================
# TIME MACHINE PROBABILITY & HISTORICAL REPLAY ENGINE
# =============================================================================

class TimeMachineAgent:
    """
    Agent 5: Time Machine Historical Simulation & Probability Engine.
    Estimates candle-based setup performance without historical order books, news or account state,
    with realistic intrabar event ordering, friction deduction, Wilson 95% CI,
    bootstrap expectancy estimation, and rolling walk-forward out-of-sample partitions.
    """

    def __init__(
        self,
        client: Optional[DeltaExchangeClient] = None,
        min_win_rate_pct: Optional[float] = None,
        min_expected_value_r: float = MIN_NET_EV,
        lookback_candles: Optional[int] = 400,
        lookback_days: int = 90,
        max_simulation_bars: int = 96,
        min_sample_size: Optional[int] = None,
        min_oos_sample_size: Optional[int] = None
    ):
        self.client = client
        self._explicit_min_win_rate = min_win_rate_pct is not None
        self.min_win_rate_pct = float(min_win_rate_pct) if min_win_rate_pct is not None else 38.0
        self.min_expected_value_r = max(MIN_NET_EV, min_expected_value_r)
        self.lookback_days = max(90, min(180, int(lookback_days or 90)))
        self.lookback_candles = lookback_candles if lookback_candles is not None else (self.lookback_days * 96)
        self._history_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self.max_simulation_bars = max_simulation_bars
        default_min_samples = int(os.getenv("TIME_MACHINE_MIN_SAMPLES", "15"))
        self.min_sample_size = min_sample_size if min_sample_size is not None else default_min_samples
        default_min_oos = int(os.getenv("TIME_MACHINE_MIN_OOS_SAMPLES", "5"))
        self.min_oos_sample_size = min_oos_sample_size if min_oos_sample_size is not None else default_min_oos

        self.min_oos_sample_size = max(5, self.min_oos_sample_size)
        self._funding_cache = {}

    def _funding_rates(self, symbol, start, end, interval):
        # Cache only complete settlement ranges. Refresh at the next settlement.
        first = (start // interval + 1) * interval
        last = end // interval * interval
        if last < first:
            return {}
        key = (symbol, interval)
        cached = self._funding_cache.get(key, {})
        if first in cached and last in cached:
            return cached
        rates = self.client.get_funding_history(symbol, first, last + 1)
        if all(ts in rates for ts in range(first, last + 1, interval)):
            self._funding_cache[key] = rates
        return rates

    def paper_inputs(self, symbol, interval):
        """Read previously fetched public data without adding scanner requests."""
        cached = self._history_cache.get(f"{symbol}:1:2")
        return (cached[1] if cached else None), self._funding_cache.get((symbol, interval), {})

    def paper_windows(self, setup, candles_15m, candles_1h, **inputs):
        """Evaluate fixed research windows on data available at the decision."""
        windows = PAPER_WINDOWS[setup["symbol"]]
        asof = int(setup["ts"])
        if asof % 900:
            raise ValueError("Expected a closed 15-minute decision boundary")

        def slice_bars(data, step, days):
            t = data["t"]
            left = bisect.bisect_left(t, asof - asof % step - days * 86400)
            right = bisect.bisect_right(t, asof - step)
            if right - left != days * 86400 // step:
                raise ValueError(f"Incomplete {days}-day history for {step}s candles")
            return {k: data[k][left:right] for k in "tohlcv"}

        if (inputs.get("product") or {}).get("symbol", setup["symbol"]) != setup["symbol"]:
            raise ValueError("Archived product does not match the decision")
        if inputs.get("funding_rates") is None:
            raise ValueError("Paper comparisons require archived funding rates")
        research = copy(self)
        research.client = None
        reports = {}
        for days in sorted(set(windows) | {90}):
            research.lookback_days = days
            research.lookback_candles = days * 96
            report = research.simulate_setup(
                setup, slice_bars(candles_15m, 900, days), slice_bars(candles_1h, 3600, days),
                _allow_lookback_extension=False, _recent_days=windows[0], **inputs)
            report.update(paper_only=True, would_pass=report["passed"], passed=False)
            reports[days] = report
        return {"paper_only": True, "passed": False, "windows": windows, "reports": reports,
                "would_pass": all(reports[d]["would_pass"] for d in windows)}

    def _matches_historical_strategy(
        self,
        strategy_name: str,
        side: str,
        i: int,
        opens: List[float],
        highs: List[float],
        lows: List[float],
        closes: List[float],
        volumes: List[float],
        rsi: List[float],
        ema21: List[float],
        ema50: List[float],
        vwap: List[float],
        macd_hist: List[float],
        h1_closes: List[float],
        h1_ema21: List[float],
        h1_rsi: List[float],
        vol_sma20: List[float],
        symbol: str = "BTCUSD",
        candles_5m: Optional[Dict[str, Any]] = None,
        hourly_liquidity=None,
    ) -> bool:
        """
        Match candle features for the requested setup family. Live news, depth,
        portfolio rules and the full confluence score are unavailable historically.
        Strictly zero lookahead: bar i only accesses historical data <= i.
        """
        if i < 49 or h1_closes[i] is None or h1_ema21[i] is None:
            return False

        c_price = closes[i]
        c_open = opens[i]
        c_high = highs[i]
        c_low = lows[i]
        c_rsi = rsi[i]
        c_ema21 = ema21[i]
        c_ema50 = ema50[i]
        c_vwap = vwap[i]
        c_hist = macd_hist[i] if i < len(macd_hist) else 0.0
        p_hist = macd_hist[i - 1] if 0 < i < len(macd_hist) else c_hist
        c_vol = volumes[i]
        v_sma = vol_sma20[i] if i < len(vol_sma20) and vol_sma20[i] > 0 else 1.0

        # HTF 1H Context (closed 1H bars only)
        h1_c = h1_closes[i] if i < len(h1_closes) else c_price
        h1_ema = h1_ema21[i] if i < len(h1_ema21) else c_ema21
        h1_bullish = h1_c >= h1_ema
        h1_bearish = h1_c <= h1_ema

        # Zero-lookahead slice of 15m bars up to bar i (last 60 bars max for rolling calculation)
        w_start = max(0, i - 60)
        c_slice = closes[w_start:i + 1]
        h_slice = highs[w_start:i + 1]
        l_slice = lows[w_start:i + 1]
        o_slice = opens[w_start:i + 1]
        v_slice = volumes[w_start:i + 1]

        strat_lower = strategy_name.lower()
        if "sweep" in strat_lower:
            if reversal_trap(side, c_open, c_high, c_low, c_price):
                return False
            liquidity = hourly_liquidity if "1h" in strat_lower else analyze_liquidity_pools_and_sweeps(
                highs=h_slice, lows=l_slice, closes=c_slice, opens=o_slice, volumes=v_slice)
            if not liquidity or not confirmed_sweep(liquidity, side):
                return False
            extreme = float(liquidity.get("sweep_wick_extreme") or 0)
            return not extreme or (c_price >= extreme if side == "buy" else c_price <= extreme)

        smc_res = analyze_market_structure_bos_choch(
            highs=h_slice, lows=l_slice, closes=c_slice, opens=o_slice, pivot_window=2
        )
        bos_detected = smc_res.get("bos_detected", False)
        choch_detected = smc_res.get("choch_detected", False)
        structure_type = smc_res.get("structure_type", "NORMAL")

        # 2. Fair Value Gaps (FVG) and 50% Consequent Encroachment (CE)
        fvg_res = detect_fair_value_gaps(
            highs=h_slice, lows=l_slice, closes=c_slice, opens=o_slice, min_gap_pct=0.03
        )
        # 3. Liquidity Sweeps (BSL/SSL)
        liq_res = analyze_liquidity_pools_and_sweeps(
            highs=h_slice, lows=l_slice, closes=c_slice, opens=o_slice, volumes=v_slice
        )
        sweep_type = liq_res.get("sweep_type", "NONE")
        mss_confirmed = liq_res.get("mss_confirmed", False)

        recent_low = min(lows[max(0, i - 10):i])
        recent_high = max(highs[max(0, i - 10):i])

        # Fast O(1) Candlestick Footprint Delta & Absorption Check
        bar_rng = max(c_high - c_low, 1e-6)
        uw_ratio = (c_high - max(c_open, c_price)) / bar_rng
        lw_ratio = (min(c_open, c_price) - c_low) / bar_rng
        wick_f = (2.0 * (c_price - c_low) - (c_high - c_low)) / bar_rng
        body_f = (c_price - c_open) / bar_rng
        fp_delta = 0.55 * wick_f + 0.45 * body_f
        fp_bullish = (c_vol >= 1.10 * v_sma and lw_ratio >= 0.35) or (fp_delta >= 0.15 and c_vol >= 0.90 * v_sma)
        fp_bearish = (c_vol >= 1.10 * v_sma and uw_ratio >= 0.35) or (fp_delta <= -0.15 and c_vol >= 0.90 * v_sma)

        # Sideways / Range-Bound Chop Filter (Kaufman 14-bar Efficiency Ratio + EMA21/EMA50 spread)
        er_win = 14
        is_sideways_chop = False
        if i >= er_win:
            net_move = abs(closes[i] - closes[i - er_win])
            path_sum = sum(abs(closes[k] - closes[k - 1]) for k in range(i - er_win + 1, i + 1))
            eff_ratio = (net_move / path_sum) if path_sum > 0 else 0.0
            ema_sep = abs(c_ema21 - c_ema50) / max(c_ema50, 1e-6)
            is_sideways_chop = (eff_ratio < 0.20 and ema_sep < 0.003)

        is_sweep_strat = any(k in strat_lower for k in ("ssl", "bsl", "sweep", "trap", "reversal"))
        if is_sideways_chop:
            if not is_sweep_strat:
                return False
            # In sideways markets, only allow sweeps at clear boundary extremes with strong absorption
            if c_vol < 1.25 * v_sma or max(uw_ratio, lw_ratio) < 0.42:
                return False

        # Optional 5M confirmation alignment if 5M candles are provided
        if candles_5m and "c" in candles_5m and len(candles_5m["c"]) > 0:
            c5 = candles_5m["c"]
            o5 = candles_5m.get("o", c5)
            if len(c5) >= 2:
                # 5M candle body direction check
                if side == "buy" and c5[-1] < o5[-1] and c5[-2] < o5[-2]:
                    return False
                elif side == "sell" and c5[-1] > o5[-1] and c5[-2] > o5[-2]:
                    return False

        if side == "buy":
            # 1. Sweep setup (Institutional_SSL_Sweep / Reversal) - Verified by SMC Sweep, Footprint & MSS Body Close
            if "ssl" in strat_lower or "sweep" in strat_lower or "trap" in strat_lower or "reversal" in strat_lower:
                sweep_ok = (sweep_type == "BULLISH_SSL_SWEEP" and mss_confirmed) or (c_low < recent_low and c_price > recent_low and lw_ratio >= 0.38)
                mss_bull = c_price > c_open and c_rsi >= 38
                return sweep_ok and mss_bull and fp_bullish and (h1_bullish or c_rsi < 35 or not h1_bearish)

            # 2. Pullback setup (Intraday_EMA_Pullback_Scalp_Long)
            if "pullback" in strat_lower or "ema" in strat_lower:
                pullback_test = c_low <= c_ema21 * 1.002 and c_price >= c_ema21 * 0.998
                rsi_ok = 40.0 <= c_rsi <= 75.0
                vwap_ok = c_price >= c_vwap * 0.996
                macd_ok = c_hist >= 0 or c_hist > p_hist
                return pullback_test and rsi_ok and vwap_ok and macd_ok and h1_bullish

            # 2b. Scale-In / Pyramid setup (ScaleIn_Pyramid_BUY)
            if "scalein" in strat_lower or "pyramid" in strat_lower:
                return (c_price >= c_ema21 * 0.996) and (45.0 <= c_rsi <= 80.0) and h1_bullish

            # 3. Breakout setup (Institutional_Bullish_Breakout_Long)
            if "breakout" in strat_lower:
                # Anti-Trap check: Reject breakout if candle rejected high and closed back inside, or formed severe upper rejection wick
                candle_range = max(c_high - c_low, 1e-6)
                upper_wick = c_high - max(c_open, c_price)
                lower_wick = min(c_open, c_price) - c_low
                is_trap = (c_high > recent_high and c_price < recent_high) or (upper_wick > 0.35 * candle_range and upper_wick > 2.0 * lower_wick)
                if is_trap:
                    return False
                breakout = (c_high > recent_high or bos_detected) and c_price > c_ema21
                rsi_ok = 40.0 <= c_rsi <= 80.0
                macd_ok = (c_hist >= 0 or c_hist > p_hist)
                return breakout and rsi_ok and h1_bullish and fp_bullish and macd_ok and c_vol >= 0.90 * v_sma

            # 4. Momentum Impulse (High_Volume_Momentum_Impulse)
            if "momentum" in strat_lower or "impulse" in strat_lower:
                vol_surge = c_vol >= 1.15 * v_sma or (c_price > c_open and c_rsi >= 48)
                strong_body = (c_price - c_open) > 0 and (c_price - c_open) / max(0.0001, (c_high - c_low)) >= 0.40
                trend_ok = (c_price > c_ema21 or bos_detected) and h1_bullish
                return vol_surge and strong_body and trend_ok

            # 4. FVG Retest (Institutional_SMC_Bullish_FVG_Retest) - 50% Consequent Encroachment (CE)
            if "fvg" in strat_lower:
                active_fvg_retest = fvg_res.get("retest_type") == "BULLISH_FVG_RETEST"
                return active_fvg_retest and c_price >= c_vwap * 0.995 and h1_bullish and fp_bullish and (c_hist >= 0 or c_hist > p_hist) and c_vol >= 0.90 * v_sma

            # Default / Generic High Confluence Buy: Full SMC Confluence Model
            swept_low = (sweep_type == "BULLISH_SSL_SWEEP") or (c_low < recent_low and c_price > recent_low)
            is_oversold_bounce = c_rsi < 38 and c_price > c_open
            trend_aligned = (c_price >= c_ema21 or c_ema21 >= c_ema50 or "BULLISH" in structure_type) and h1_bullish
            is_breakout = (c_high > recent_high or bos_detected) and trend_aligned
            is_ema_bounce = c_low <= c_ema21 * 1.002 and c_price >= c_ema21 and trend_aligned
            is_momentum_impulse = c_price > c_open and c_rsi >= 45 and trend_aligned
            is_macd_confirmed = c_hist >= 0 or c_hist > p_hist
            is_vwap_aligned = c_price >= c_vwap * 0.995

            return (swept_low or is_oversold_bounce or is_breakout or is_ema_bounce or is_momentum_impulse) and (trend_aligned or is_macd_confirmed) and is_vwap_aligned

        elif side == "sell":
            # 1. Sweep setup (Institutional_BSL_Sweep / Reversal) - Verified by SMC Sweep, Footprint & MSS Body Close
            if "bsl" in strat_lower or "sweep" in strat_lower or "trap" in strat_lower or "reversal" in strat_lower:
                sweep_ok = (sweep_type == "BEARISH_BSL_SWEEP" and mss_confirmed) or (c_high > recent_high and c_price < recent_high and uw_ratio >= 0.38)
                mss_bear = c_price < c_open and c_rsi <= 62
                return sweep_ok and mss_bear and fp_bearish and (h1_bearish or c_rsi > 65 or not h1_bullish)

            # 2. Pullback setup (Intraday_EMA_Pullback_Scalp_Short)
            if "pullback" in strat_lower or "ema" in strat_lower:
                pullback_test = c_high >= c_ema21 * 0.998 and c_price <= c_ema21 * 1.002
                rsi_ok = 25.0 <= c_rsi <= 60.0
                vwap_ok = c_price <= c_vwap * 1.004
                macd_ok = c_hist <= 0 or c_hist < p_hist
                return pullback_test and rsi_ok and vwap_ok and macd_ok and h1_bearish

            # 2b. Scale-In / Pyramid setup (ScaleIn_Pyramid_SELL)
            if "scalein" in strat_lower or "pyramid" in strat_lower:
                return (c_price <= c_ema21 * 1.004) and (20.0 <= c_rsi <= 60.0) and h1_bearish

            # 3. Breakdown setup (Institutional_Bearish_Breakdown_Short)
            if "breakdown" in strat_lower or "breakout" in strat_lower:
                # Anti-Trap check: Reject breakdown if candle rejected low and closed back inside, or formed severe lower rejection wick
                candle_range = max(c_high - c_low, 1e-6)
                lower_wick = min(c_open, c_price) - c_low
                upper_wick = c_high - max(c_open, c_price)
                is_trap = (c_low < recent_low and c_price > recent_low) or (lower_wick > 0.35 * candle_range and lower_wick > 2.0 * upper_wick)
                if is_trap:
                    return False
                breakdown = (c_low < recent_low or bos_detected) and c_price < c_ema21
                rsi_ok = 20.0 <= c_rsi <= 55.0
                macd_ok = (c_hist <= 0 or c_hist < p_hist)
                return breakdown and rsi_ok and h1_bearish and fp_bearish and macd_ok and c_vol >= 0.90 * v_sma

            # 4. Momentum Impulse (High_Volume_Momentum_Impulse)
            if "momentum" in strat_lower or "impulse" in strat_lower:
                vol_surge = c_vol >= 1.15 * v_sma or (c_open > c_price and c_rsi <= 52)
                strong_body = (c_open - c_price) > 0 and (c_open - c_price) / max(0.0001, (c_high - c_low)) >= 0.40
                trend_ok = (c_price < c_ema21 or bos_detected) and h1_bearish
                return vol_surge and strong_body and trend_ok

            # 5. FVG Retest (Institutional_SMC_Bearish_FVG_Retest) - 50% Consequent Encroachment (CE)
            if "fvg" in strat_lower:
                active_fvg_retest = fvg_res.get("retest_type") == "BEARISH_FVG_RETEST"
                return active_fvg_retest and c_price <= c_vwap * 1.005 and h1_bearish and fp_bearish and (c_hist <= 0 or c_hist < p_hist) and c_vol >= 0.90 * v_sma

            # Default / Generic High Confluence Sell: Full SMC Confluence Model
            swept_high = (sweep_type == "BEARISH_BSL_SWEEP") or (c_high > recent_high and c_price < recent_high)
            is_overbought_reject = c_rsi > 62 and c_price < c_open
            trend_aligned = (c_price <= c_ema21 or c_ema21 <= c_ema50 or "BEARISH" in structure_type) and h1_bearish
            is_breakdown = (c_low < recent_low or bos_detected) and trend_aligned
            is_ema_reject = c_high >= c_ema21 * 0.998 and c_price <= c_ema21 and trend_aligned
            is_momentum_impulse = c_price < c_open and c_rsi <= 55 and trend_aligned
            is_macd_confirmed = c_hist <= 0 or c_hist < p_hist
            is_vwap_aligned = c_price <= c_vwap * 1.005

            return (swept_high or is_overbought_reject or is_breakdown or is_ema_reject or is_momentum_impulse) and (trend_aligned or is_macd_confirmed) and is_vwap_aligned

        return False

    def _fetch_chunked_candles(self, symbol: str, resolution: str, total_days: int) -> Dict[str, Any]:
        """Fetch 90-180 days of historical candles in chunks of up to 1920 closed bars."""
        if not self.client:
            return {}
        cache_key = f"{symbol}:{resolution}:{total_days}"
        now = int(time.time())
        cached = self._history_cache.get(cache_key)
        step = int(resolution) * 60
        cache_period = max(step, 900)  # only fully closed quarter-hours enter replay
        if cached and now // cache_period == cached[0] // cache_period and len(cached[1].get("c", [])) >= 60:
            return cached[1]

        chunk_days = max(1, 1920 * step // 86400)
        end_t = now - now % step - 1
        start_t = end_t + 1 - total_days * 86400
        by_ts: Dict[int, Tuple[float, float, float, float, float]] = {}

        cur_end = end_t
        while cur_end > start_t:
            cur_start = max(start_t, cur_end + 1 - (chunk_days * 86400))
            res = self.client.get_candles(symbol, resolution=resolution, from_time=cur_start, to_time=cur_end)
            batch = res.get("result", {}) if res and res.get("success") else {}
            if not batch or not batch.get("c"):
                break
            ts_list = batch.get("t", [])
            o_list = batch.get("o", [])
            h_list = batch.get("h", [])
            l_list = batch.get("l", [])
            c_list = batch.get("c", [])
            v_list = batch.get("v", [])
            if not ts_list or any(len(series) != len(ts_list) for series in (o_list, h_list, l_list, c_list, v_list)):
                return {}
            for idx, ts in enumerate(ts_list):
                ts_i = int(ts)
                if not start_t <= ts_i <= end_t:
                    continue
                values = (
                    float(o_list[idx]),
                    float(h_list[idx]),
                    float(l_list[idx]),
                    float(c_list[idx]),
                    float(v_list[idx]),
                )
                if ts_i in by_ts and by_ts[ts_i] != values:
                    return {}
                by_ts[ts_i] = values
            if cur_start <= start_t or len(c_list) < 50:
                break
            cur_end = cur_start - 1

        if not by_ts:
            return {}
        sorted_ts = sorted(by_ts.keys())
        if sorted_ts != list(range(start_t, end_t + 1, step)):
            return {}
        merged = {
            "t": sorted_ts,
            "o": [by_ts[t][0] for t in sorted_ts],
            "h": [by_ts[t][1] for t in sorted_ts],
            "l": [by_ts[t][2] for t in sorted_ts],
            "c": [by_ts[t][3] for t in sorted_ts],
            "v": [by_ts[t][4] for t in sorted_ts],
        }
        self._history_cache[cache_key] = (now, merged)
        return merged

    def simulate_demo_scalp(self, symbol, end, sideways, side="sell"):
        """Separate execution horizon for the 1:2 India demo experiment."""
        from paper_scalp.history import evidence
        return dict(evidence(symbol, end, sideways, side))

    def simulate_setup(
        self,
        setup: Dict[str, Any],
        candles_15m: Optional[Dict[str, Any]] = None,
        candles_1h: Optional[Dict[str, Any]] = None,
        candles_5m: Optional[Dict[str, Any]] = None,
        candles_1m: Optional[Dict[str, Any]] = None,
        _allow_lookback_extension: bool = True, *,
        product=None, funding_rates=None, _recent_days=30, advisory_end=None
    ) -> Dict[str, Any]:
        """
        Run multi-timeframe walk-forward simulation with realistic intrabar event ordering,
        trade-by-trade net expectancy, Wilson 95% confidence bounds, rolling out-of-sample
        partitions, and Delta Exchange contract friction.
        Fails closed with INSUFFICIENT_DATA or INSUFFICIENT_SAMPLE if statistical evidence is absent.
        """
        symbol = setup.get("symbol", "BTCUSD")
        side = setup.get("side", "buy").lower()
        strategy_name = setup.get("strategy_id") or setup.get("strategy_name", "") or setup.get("thesis", "")
        entry = float(setup.get("entry_price", 0.0))
        sl = float(setup.get("stop_loss_price", 0.0))
        tp = float(setup.get("take_profit_price", 0.0))

        # Check geometry sanity
        if (side not in ("buy", "sell") or not all(math.isfinite(x) and x > 0 for x in (entry, sl, tp))
                or entry == sl or entry == tp):
            return {
                "passed": False,
                "verdict": "VETOED_INVALID_PRICES",
                "sample_size": 0,
                "wins": 0,
                "losses": 0,
                "breakevens": 0,
                "timeouts": 0,
                "win_rate_pct": 0.0,
                "wilson_ci_lower_pct": 0.0,
                "expected_value_r": 0.0,
                "gross_expected_value_r": 0.0,
                "profit_factor": 0.0,
                "reason": "VETOED_INVALID_PRICES: Invalid or inverted entry, stop loss, or take profit values."
            }

        if side == "buy" and (sl >= entry or tp <= entry):
            return {
                "passed": False,
                "verdict": "VETOED_INVALID_PRICES",
                "sample_size": 0,
                "wins": 0,
                "losses": 0,
                "breakevens": 0,
                "timeouts": 0,
                "win_rate_pct": 0.0,
                "wilson_ci_lower_pct": 0.0,
                "expected_value_r": 0.0,
                "gross_expected_value_r": 0.0,
                "profit_factor": 0.0,
                "reason": f"VETOED_INVALID_PRICES: For BUY setup, SL ({sl}) must be < entry ({entry}) and TP ({tp}) > entry."
            }
        elif side == "sell" and (sl <= entry or tp >= entry):
            return {
                "passed": False,
                "verdict": "VETOED_INVALID_PRICES",
                "sample_size": 0,
                "wins": 0,
                "losses": 0,
                "breakevens": 0,
                "timeouts": 0,
                "win_rate_pct": 0.0,
                "wilson_ci_lower_pct": 0.0,
                "expected_value_r": 0.0,
                "gross_expected_value_r": 0.0,
                "profit_factor": 0.0,
                "reason": f"VETOED_INVALID_PRICES: For SELL setup, SL ({sl}) must be > entry ({entry}) and TP ({tp}) < entry."
            }

        sl_dist_pct = abs(entry - sl) / entry
        tp_dist_pct = abs(tp - entry) / entry
        planned_rr = tp_dist_pct / sl_dist_pct if sl_dist_pct > 0 else 2.0

        from src.config import india_demo, ENTRY_SYMBOLS
        practical = symbol in ENTRY_SYMBOLS and (india_demo(self.client) or advisory_end is not None)
        five_ok, _, five = validate_candle_data(candles_5m, 2, interval=300)

        # Ingest / fetch 90-180 days of historical candles if absent or shorter than lookback_candles
        if not candles_15m or len(candles_15m.get("c", [])) < self.lookback_candles:
            if self.client and not practical:
                try:
                    fetched_15m = self._fetch_chunked_candles(symbol, resolution="15", total_days=self.lookback_days)
                    if fetched_15m and len(fetched_15m.get("c", [])) >= len((candles_15m or {}).get("c", [])):
                        candles_15m = fetched_15m
                except Exception as e:
                    logger.error(f"TimeMachine: Failed to fetch 15m candles for {symbol}: {e}")

        if candles_15m and candles_15m.get("t") and self.client:
            from multiagent_team.data_validator import closed_candles
            candles_15m = closed_candles(candles_15m, 900, time.time())
        # Validate 15m candle series
        is_valid, err_msg, clean_15m = validate_candle_data(candles_15m, min_bars=60)
        if is_valid and self.client and len(clean_15m["c"]) > self.lookback_candles:
            clean_15m = {k: v[-self.lookback_candles:] for k, v in clean_15m.items()}
        if is_valid and practical and (not clean_15m["t"] or (advisory_end or time.time())-clean_15m["t"][-1] > 1800):
            is_valid, err_msg = False, "Missing or stale 15m history."
        if is_valid and self.client and not practical and len(clean_15m["c"]) < self.lookback_candles:
            is_valid, err_msg = False, "Incomplete historical lookback."
        if not is_valid:
            logger.warning(f"TimeMachine: Data validation failed for {symbol}: {err_msg}")
            return {
                "passed": False,
                "verdict": "INSUFFICIENT_DATA",
                "sample_size": 0,
                "wins": 0,
                "losses": 0,
                "breakevens": 0,
                "timeouts": 0,
                "win_rate_pct": 0.0,
                "wilson_ci_lower_pct": 0.0,
                "expected_value_r": 0.0,
                "gross_expected_value_r": 0.0,
                "profit_factor": 0.0,
                "reason": f"INSUFFICIENT_DATA: {err_msg} Real statistical simulation cannot be executed."
            }

        closes = clean_15m["c"]
        highs = clean_15m["h"]
        lows = clean_15m["l"]
        opens = clean_15m["o"]
        volumes = clean_15m["v"]
        timestamps = clean_15m.get("t", [])
        total_bars = len(closes)

        supplied_rates = funding_rates
        live = self.client is not None and not practical
        demo_feed = practical and getattr(self.client, "india_demo_with_live_data", False) is True
        try:
            if live:
                product = self.client.get_market_product_info(symbol)
                if not isinstance(product, dict) or product.get("taker_commission_rate") is None or not (
                        product.get("product_specs") or {}).get("rate_exchange_interval"):
                    raise ValueError("Incomplete product fee or funding metadata")
            if demo_feed:
                product = self.client.get_market_product_info(symbol)
            costs = execution_costs(symbol, setup.get("spread_pct"), product)
            if live and (not timestamps or timestamps[0] % 900):
                raise ValueError("Missing settlement timestamps")
            if demo_feed and funding_rates is None:
                try:
                    funding_rates = self._funding_rates(symbol,timestamps[0],timestamps[-1],costs.interval)
                except Exception as exc:
                    logger.warning("Using estimated funding for %s (%s)",symbol,type(exc).__name__)
            if live and funding_rates is None:
                funding_rates = self._funding_rates(symbol, timestamps[0], timestamps[-1], costs.interval)
            rates = {int(t): float(v) for t, v in (funding_rates or {}).items()}
            if any(not math.isfinite(v) or abs(v) >= 100 for v in rates.values()):
                raise ValueError("Invalid funding rate")
        except Exception as exc:
            logger.warning("Replay costs unavailable for %s (%s)", symbol, type(exc).__name__)
            return {"passed": False, "verdict": "INSUFFICIENT_DATA", "sample_size": 0,
                    "reason": "Cannot verify product costs or funding history."}

        if (live or demo_feed) and candles_1m is None:
            try:
                candles_1m = self._fetch_chunked_candles(symbol, "1", 2)
            except Exception as exc:
                logger.info("No minute history for %s (%s)", symbol, type(exc).__name__)
        minute_ok, _, minutes = validate_candle_data(candles_1m, 15, interval=60)
        minute_count = simulated_bars = events = missing = excluded = 0
        regime = replay_regime(closes, total_bars - 1)

        # Ingest and chronologically align 90-180 days of 1H candle context
        if (not candles_1h or len(candles_1h.get("c", [])) < (self.lookback_days * 24 // 2)) and live:
            try:
                fetched_1h = self._fetch_chunked_candles(symbol, resolution="60", total_days=self.lookback_days)
                if fetched_1h and len(fetched_1h.get("c", [])) >= len((candles_1h or {}).get("c", [])):
                    candles_1h = fetched_1h
            except Exception as e:
                logger.debug(f"TimeMachine: 1H candles fetch failed for {symbol}: {e}")
                if not candles_1h:
                    candles_1h = None

        hourly_sweeps = {}
        if "sweep_1h" in strategy_name.lower():
            valid_hourly, _, bars = validate_candle_data(candles_1h, 21, interval=3600)
            if valid_hourly and bars["t"] and timestamps:
                for end in range(21, len(bars["t"]) + 1):
                    if bars["t"][end - 1] + 3600 > timestamps[-1] + 900:
                        break
                    first = max(0, end - 61)
                    hourly_sweeps[bars["t"][end - 1] + 3600] = analyze_liquidity_pools_and_sweeps(
                        highs=bars["h"][first:end], lows=bars["l"][first:end],
                        opens=bars["o"][first:end], closes=bars["c"][first:end],
                        volumes=bars["v"][first:end])
        htf_context = align_htf_1h_to_15m(clean_15m, candles_1h)
        h1_closes = htf_context["h1_closes"]
        h1_ema21 = htf_context["h1_ema21"]
        h1_rsi = htf_context["h1_rsi"]

        atr_series = calculate_atr(highs, lows, closes, 14)
        setup_atr = float(setup.get("atr_14") or 0)
        # Calculate indicators across history (strictly zero lookahead)
        rsi_series = calculate_rsi(closes, 14)
        ema21_series = calculate_ema(closes, 21)
        ema50_series = calculate_ema(closes, 50) if total_bars >= 50 else ema21_series
        macd_series = calculate_macd(closes)
        macd_hist = macd_series.get("histogram", [])

        # Volume 20-period moving average
        vol_sma20: List[float] = []
        for v_idx in range(total_bars):
            v_start = max(0, v_idx - 19)
            v_window = volumes[v_start:v_idx + 1]
            vol_sma20.append(sum(v_window) / len(v_window) if v_window else 1.0)

        # Session-anchored intraday VWAP series (UTC 00:00 reset)
        vwap_series = calculate_session_anchored_vwap(
            opens=opens,
            highs=highs,
            lows=lows,
            closes=closes,
            volumes=volumes,
            timestamps=timestamps
        )

        # Determine simulation holding horizon (scalp trades vs swing trades)
        sim_bars = max(1, min(self.max_simulation_bars, 24 if sl_dist_pct <= 0.005 else 96))

        # =========================================================================
        # HISTORICAL SCAN & INTRABAR SIMULATION
        # =========================================================================
        matches: List[Dict[str, Any]] = []
        i = 400 if advisory_end is not None else 30
        end_idx = total_bars - sim_bars
        ambiguous_cases = 0
        sideways_bars_count = 0
        scanned_bars_count = 0
        five_m_confirmed_matches = 0

        while i < end_idx:
            scanned_bars_count += 1
            historical_regime = replay_regime(closes, i)
            if historical_regime == "RANGE":
                separation = abs(ema21_series[i] - ema50_series[i]) / max(ema50_series[i], 1e-6)
                if separation < 0.003:
                    sideways_bars_count += 1
            if historical_regime != regime:
                excluded += 1
                i += 1
                continue
            confirmed_5m = None
            if five_ok and timestamps and five["t"]:
                cutoff = timestamps[i] + 900
                idx = bisect.bisect_right(five["t"], cutoff - 300)
                if idx >= 2 and five["t"][idx - 1] == cutoff - 300:
                    confirmed_5m = {k: five[k][idx - 2:idx] for k in ("o", "c")}
            is_match = self._matches_historical_strategy(
                symbol=symbol, candles_5m=confirmed_5m,
                hourly_liquidity=hourly_sweeps.get((timestamps[i] + 900) // 3600 * 3600) if hourly_sweeps else None,
                strategy_name=strategy_name,
                side=side,
                i=i,
                opens=opens,
                highs=highs,
                lows=lows,
                closes=closes,
                volumes=volumes,
                rsi=rsi_series,
                ema21=ema21_series,
                ema50=ema50_series,
                vwap=vwap_series,
                macd_hist=macd_hist,
                h1_closes=h1_closes,
                h1_ema21=h1_ema21,
                h1_rsi=h1_rsi,
                vol_sma20=vol_sma20
            )

            if is_match:
                sim_entry = opens[i + 1]
                if setup_atr > 0 and atr_series[i] <= 0:
                    i += 1
                    continue
                if setup_atr > 0:
                    # Preserve the original ATR multiple using only pre-entry data.
                    sl_dist_pct = min(0.009, abs(entry - sl) / setup_atr * atr_series[i] / sim_entry)
                    tp_dist_pct = planned_rr * sl_dist_pct
                    if tp_dist_pct < (costs.leg*2 if practical else 0.0045):
                        i += 1
                        continue
                trade_sim_bars = max(1, min(self.max_simulation_bars, 24 if sl_dist_pct <= 0.005 else 96))
                sim_sl = sim_entry * (1.0 - sl_dist_pct) if side == "buy" else sim_entry * (1.0 + sl_dist_pct)
                sim_tp = sim_entry * (1.0 + tp_dist_pct) if side == "buy" else sim_entry * (1.0 - tp_dist_pct)
                initial_sl = sim_sl
                reserve = costs.risk_rate(sim_entry, initial_sl)

                outcome = "TIMEOUT"
                exit_price = sim_entry
                bars_held = 0
                unit_risk = abs(sim_entry - initial_sl)
                sign = 1 if side == "buy" else -1
                volatile = bool(setup.get("is_high_volatility"))
                bracket = ReplayBracket(sim_entry, sim_sl, sim_tp, volatile, reserve)
                if confirmed_5m is not None:
                    five_m_confirmed_matches += 1
                exit_bar_idx = i + 1
                for step in range(1, trade_sim_bars + 1):
                    bar_idx = i + step
                    if bar_idx >= total_bars:
                        break
                    exit_bar_idx = bar_idx
                    bars_held = step
                    simulated_bars += 1
                    path = [(opens[bar_idx], highs[bar_idx], lows[bar_idx], closes[bar_idx])]
                    if minute_ok and timestamps and minutes["t"]:
                        start = bisect.bisect_left(minutes["t"], timestamps[bar_idx])
                        stop = start + 15
                        if (stop <= len(minutes["t"]) and minutes["t"][start] == timestamps[bar_idx]
                                and max(minutes["h"][start:stop]) == highs[bar_idx]
                                and min(minutes["l"][start:stop]) == lows[bar_idx]
                                and minutes["o"][start] == opens[bar_idx]
                                and minutes["c"][stop - 1] == closes[bar_idx]):
                            minute_count += 1
                            path = zip(*(minutes[k][start:stop] for k in "ohlc"))

                    for op, high, low, close in path:
                        fill = bracket.step(op, high, low, close)
                        if fill is not None:
                            exit_price = fill
                            outcome = "FILLED"
                            break
                        exit_price = close
                    if outcome != "TIMEOUT":
                        break

                if outcome == "TIMEOUT" and bars_held < trade_sim_bars:
                    break
                if bracket.ambiguous:
                    ambiguous_cases += 1

                funding = 0.0
                if timestamps:
                    funding, count, absent = funding_cost(
                        rates, costs.interval, timestamps[i + 1], timestamps[exit_bar_idx], opens, i + 1, sign)
                    events += count
                    missing += absent
                    if practical:
                        funding += .0001 * absent  # estimated debit per missing settlement
                execution = costs.round_trip(sim_entry, exit_price)
                gross_return_pct = sign * (exit_price - sim_entry) / sim_entry
                net_return_pct = gross_return_pct - execution - funding
                risk_fraction = unit_risk / sim_entry + reserve
                gross_r = gross_return_pct / risk_fraction
                net_r = net_return_pct / risk_fraction

                if outcome == "FILLED":
                    outcome = "WIN" if net_r > 0 else ("LOSS" if net_r < 0 else "BREAKEVEN")
                matches.append({
                    "bar_index": i,
                    "entry_price": sim_entry,
                    "exit_price": exit_price,
                    "outcome": outcome,
                    "bars_held": bars_held,
                    "max_adverse_pct": bracket.max_adverse * 100.0,
                    "gross_return_pct": gross_return_pct,
                    "net_return_pct": net_return_pct,
                    "execution": execution,
                    "funding": funding,
                    "gross_r": gross_r,
                    "net_r": net_r,
                    "ambiguity_resolved": bracket.ambiguous
                })

                # Embargo step: skip forward past the holding duration to eliminate overlapping trade leakage
                i += max(bars_held, 4)
            else:
                i += 1

        if advisory_end is not None:
            return {"observations":[(timestamps[m["bar_index"]],m["net_r"]) for m in matches]}
        if practical:
            from paper_scalp.history import assess
            values = [m["net_r"] for m in matches]
            stats = assess([dict(net_r=x,normal_r=x) for x in values])
            wins = sum(x>0 for x in values)
            return dict(stats,policy="REGULAR_DEMO",verdict=stats["status"],candles=total_bars,
                        wins=wins,losses=sum(x<0 for x in values),ambiguous_cases=ambiguous_cases,
                        timeouts=sum(m["outcome"]=="TIMEOUT" for m in matches),
                        wilson_ci_lower_pct=calculate_wilson_lower_bound(wins,len(values)) if values else None,
                        regime=regime,risk_cost_rate=costs.risk_rate(entry,sl),
                        taker_rate=costs.taker,funding_interval_s=costs.interval,missing_funding=missing,
                        spread_bps=costs.spread*10000,slippage_bps=costs.slippage*10000,
                        minute_bars_used=minute_count,lookback_days=total_bars/96,
                        five_m_coverage_pct=100*five_m_confirmed_matches/max(1,len(values)),
                        reason=f"Recent {regime} replay {stats['status']} · {len(values)} trades")
        total_matches = len(matches)
        wins = sum(1 for m in matches if m["outcome"] == "WIN")
        losses = sum(1 for m in matches if m["outcome"] == "LOSS")
        breakevens = sum(1 for m in matches if m["outcome"] == "BREAKEVEN")
        timeouts = sum(1 for m in matches if m["outcome"] == "TIMEOUT")
        decisive_trades = wins + losses

        # Minimum sample size verification: check 10-trade high-edge exception before 180-day extension
        min_required_decisive = max(self.min_sample_size, 15)
        pre_raw_wr = (wins * 100.0 / decisive_trades) if decisive_trades > 0 else 0.0
        pre_raw_ev = (sum(m["net_r"] for m in matches) / len(matches)) if matches else 0.0
        pre_effective_min = 10 if (pre_raw_wr >= 45.0 and pre_raw_ev >= 0.08 and min_required_decisive == 15) else min_required_decisive
        if (
            decisive_trades < pre_effective_min
            and _allow_lookback_extension
            and self.lookback_days < 180
            and self.client
        ):
            # Adaptive lookback extension: one retry at the 180-day ceiling before
            # failing closed, so slow-frequency setup types are judged on enough data.
            extended_days = 180
            logger.info(
                "TIME-MACHINE: %s %s yielded only %d decisive trades in %d-day window; "
                "retrying with %d-day lookback extension.",
                setup.get("symbol", "?"), setup.get("side", "?"),
                decisive_trades, self.lookback_days, extended_days,
            )
            fetched_15m_ext = self._fetch_chunked_candles(symbol, resolution="15", total_days=extended_days)
            fetched_1h_ext = self._fetch_chunked_candles(symbol, resolution="60", total_days=extended_days)
            if fetched_15m_ext and len(fetched_15m_ext.get("c", [])) > total_bars:
                extended = copy(self)
                extended.lookback_days = extended_days
                extended.lookback_candles = extended_days * 96
                extended_result = extended.simulate_setup(
                    setup, candles_15m=fetched_15m_ext, candles_1h=fetched_1h_ext or None,
                    candles_5m=candles_5m, candles_1m=candles_1m, _allow_lookback_extension=False,
                    funding_rates=supplied_rates, _recent_days=_recent_days)
                extended_result["lookback_extended"] = True
                if extended_result.get("passed") and matches and sum(m["net_r"] for m in matches) < 0:
                    extended_result.update(passed=False, verdict="REJECTED",
                                           failed_checks=["primary_ev"],
                                           reason="Negative primary-window net EV before extension.")
                if extended_result.get("verdict") == "INSUFFICIENT_SAMPLE":
                    extended_result["reason"] += f" Still insufficient after {extended_days} days."
                return extended_result
        # Calculate empirical win rate on filled trades
        win_rate = round((wins / max(1, decisive_trades)) * 100.0, 1)
        wilson_lower = calculate_wilson_lower_bound(wins, decisive_trades)

        # Realized net expectancy across all filled and closed trades (including timeouts and breakevens)
        all_net_r = [m["net_r"] for m in matches]
        all_gross_r = [m["gross_r"] for m in matches]
        net_ev_r = round(sum(all_net_r) / len(all_net_r), 2) if all_net_r else 0.0
        gross_ev_r = round(sum(all_gross_r) / len(all_gross_r), 2) if all_gross_r else 0.0

        # Decisive trade metrics (Wins and Losses only)
        decisive_matches = [m for m in matches if m["outcome"] in ("WIN", "LOSS")]
        decisive_ev_r = round(sum(m["net_r"] for m in decisive_matches) / len(decisive_matches), 2) if decisive_matches else 0.0
        decisive_losses = abs(sum(m["net_r"] for m in matches if m["outcome"] == "LOSS"))

        # Include every realized loss, even timeouts and fee-negative scratch exits.
        gross_profits = sum(m["net_r"] for m in matches if m["net_r"] > 0)
        real_losses = -sum(m["net_r"] for m in matches if m["net_r"] < 0)
        decisive_profits = sum(m["net_r"] for m in decisive_matches if m["outcome"] == "WIN")
        decisive_profit_factor = round(decisive_profits / decisive_losses, 2) if decisive_losses > 0 else (10.0 if decisive_profits > 0 else 0.0)

        if real_losses > 0:
            profit_factor = round(gross_profits / real_losses, 2)
        elif gross_profits > 0:
            profit_factor = 10.0  # Cap representation for zero-loss runs
        else:
            profit_factor = 0.0

        # Drawdown and Risk Metrics
        cumulative_r = 0.0
        peak_r = 0.0
        max_dd_r = 0.0
        consecutive_losses = 0
        max_consecutive_losses = 0

        for m in matches:
            cumulative_r += m["net_r"]
            if cumulative_r > peak_r:
                peak_r = cumulative_r
            dd = peak_r - cumulative_r
            if dd > max_dd_r:
                max_dd_r = dd

            if m["net_r"] < 0:
                consecutive_losses += 1
                if consecutive_losses > max_consecutive_losses:
                    max_consecutive_losses = consecutive_losses
            elif m["net_r"] > 0:
                consecutive_losses = 0

        recovery_factor = round(cumulative_r / max_dd_r, 2) if max_dd_r > 0 else (round(cumulative_r, 2) if cumulative_r > 0 else 0.0)

        # Sharpe and Sortino Ratios (if N >= 6)
        sharpe_ratio = None
        sortino_ratio = None
        if len(all_net_r) >= 6:
            mean_r = sum(all_net_r) / len(all_net_r)
            var_r = sum((x - mean_r) ** 2 for x in all_net_r) / (len(all_net_r) - 1)
            std_r = math.sqrt(var_r) if var_r > 0 else 0.0
            if std_r > 0:
                sharpe_ratio = round((mean_r / std_r) * math.sqrt(252 * 4), 2)

            downside_sq = [x ** 2 for x in all_net_r if x < 0]
            if downside_sq:
                downside_std = math.sqrt(sum(downside_sq) / len(downside_sq))
                if downside_std > 0:
                    sortino_ratio = round((mean_r / downside_std) * math.sqrt(252 * 4), 2)

        # Bootstrap Confidence Interval for Net Expectancy
        block_size = max(1, round(total_matches ** (1 / 3)))
        bootstrap_ci_net_ev = bootstrap_mean_confidence_interval(all_net_r, block_size=block_size)
        recent = [m for m in matches if m["bar_index"] >= total_bars - _recent_days * 96]
        recent_n = sum(m["outcome"] in ("WIN", "LOSS") for m in recent)
        recent_ev = sum(m["net_r"] for m in recent) / len(recent) if recent else None

        # =========================================================================
        # ROLLING WALK-FORWARD OUT-OF-SAMPLE VALIDATION
        # =========================================================================
        # Partition data into 3 rolling chronological windows with embargo separation
        # Each window evaluates: Train (first 65%) -> Embargo (buffer) -> OOS (last 35%)
        n_windows = 3
        window_size = total_bars // n_windows
        walk_forward_reports: List[Dict[str, Any]] = []
        oos_matches: List[Dict[str, Any]] = []
        w_oos, w_oos_decisive, w_oos_wins = [], [], 0

        for w in range(n_windows):
            w_start = w * window_size
            w_end = total_bars if w == n_windows - 1 else w_start + window_size
            if w_end - w_start < 50:
                continue

            w_train_end = w_start + int((w_end - w_start) * 0.65)
            w_embargo_end = min(w_train_end + sim_bars, w_end)

            w_matches = [m for m in matches if w_start <= m["bar_index"] < w_end]
            w_oos = [m for m in w_matches if m["bar_index"] >= w_embargo_end and m["bar_index"] + m["bars_held"] < w_end]
            oos_matches.extend(w_oos)

            w_oos_decisive = [m for m in w_oos if m["outcome"] in ["WIN", "LOSS"]]
            w_oos_wins = sum(1 for m in w_oos_decisive if m["outcome"] == "WIN")
            w_oos_wr = round(w_oos_wins / len(w_oos_decisive) * 100.0, 1) if w_oos_decisive else 0.0
            w_oos_ev = round(sum(m["net_r"] for m in w_oos) / len(w_oos), 2) if w_oos else 0.0

            walk_forward_reports.append({
                "window": w + 1,
                "bar_range": f"{w_start}-{w_end}",
                "train_bars": f"{w_start}-{w_train_end}",
                "oos_bars": f"{w_embargo_end}-{w_end}",
                "oos_sample_size": len(w_oos_decisive),
                "oos_win_rate_pct": w_oos_wr,
                "oos_net_ev_r": w_oos_ev
            })

        oos_decisive = [m for m in oos_matches if m["outcome"] in ["WIN", "LOSS"]]
        oos_wins = sum(1 for m in oos_decisive if m["outcome"] == "WIN")
        oos_valid = len(oos_decisive) >= self.min_oos_sample_size
        oos_win_rate = round((oos_wins / len(oos_decisive) * 100.0), 1) if oos_valid else None
        oos_ev_r = round(sum(m["net_r"] for m in oos_matches) / len(oos_matches), 2) if (oos_valid and oos_matches) else None

        avg_mae = round(sum(m["max_adverse_pct"] for m in matches) / len(matches), 2) if matches else 0.0
        avg_bars = round(sum(m["bars_held"] for m in matches) / len(matches), 1) if matches else 0.0

        # =========================================================================
        # STATISTICAL DECISION GATE (Calibrated to Asymmetric R:R & Quant Edge)
        # =========================================================================
        # Evaluate unrounded rates so display precision cannot flip a decision.
        if self._explicit_min_win_rate:
            required_wr = float(self.min_win_rate_pct)
        else:
            required_wr = 38.0 if planned_rr >= 1.95 else 55.0
        edge_passed = wins * 100 >= required_wr * decisive_trades
        ev_passed = bool(all_net_r) and sum(all_net_r) / len(all_net_r) >= self.min_expected_value_r
        pf_passed = gross_profits > 0 and gross_profits >= MIN_PROFIT_FACTOR * real_losses
        min_oos_wr = 35.0 if planned_rr >= 1.95 and not self._explicit_min_win_rate else 50.0
        latest = walk_forward_reports[-1] if walk_forward_reports else {}
        oos_lower = calculate_wilson_lower_bound(oos_wins, len(oos_decisive)) if oos_decisive else None
        oos_passed = (oos_valid and sum(m["net_r"] for m in oos_matches) >= 0
                      and oos_wins * 100 >= min_oos_wr * len(oos_decisive))
        # Streak tolerance scales with sample size
        max_allowed_streak = 6 if decisive_trades <= 30 else 8
        streak_passed = max_consecutive_losses <= max_allowed_streak

        raw_win_rate = (wins * 100.0 / decisive_trades) if decisive_trades > 0 else 0.0
        raw_net_ev = (sum(all_net_r) / len(all_net_r)) if all_net_r else 0.0
        effective_min_decisive = 10 if (raw_win_rate >= 45.0 and raw_net_ev >= 0.08 and min_required_decisive == 15) else min_required_decisive
        reasons = []
        failed_checks = []
        if decisive_trades < effective_min_decisive:
            failed_checks.append("sample")
            reasons.append(f"INSUFFICIENT_SAMPLE: {decisive_trades} decisive matches, need {effective_min_decisive}")
        incomplete = missing > 0 or (total_matches > 0 and (not timestamps or timestamps[0] % 900 != 0))
        if incomplete:
            failed_checks.append("funding")
            reasons.append(f"Incomplete funding history ({missing} missing settlements or no timestamps)")
        if recent_n < self.min_oos_sample_size:
            failed_checks.append("recent_sample")
            reasons.append(f"Insufficient recent sample ({recent_n} decisive trades)")
        elif recent_ev < 0:
            failed_checks.append("recent_ev")
            reasons.append(f"Recent {_recent_days}-day net EV negative ({recent_ev:+.3f}R)")
        if not edge_passed:
            failed_checks.append("win_rate")
            reasons.append(f"Win rate {win_rate}% below required {required_wr}%")
        if not ev_passed:
            failed_checks.append("net_ev")
            reasons.append(f"Realized Net EV {net_ev_r:+.2f}R (Decisive {decisive_ev_r:+.2f}R) below minimum {self.min_expected_value_r}R")
        if not pf_passed:
            failed_checks.append("profit_factor")
            reasons.append(f"Profit factor {profit_factor}x (Decisive {decisive_profit_factor}x) below {MIN_PROFIT_FACTOR}x")
        if not oos_passed:
            failed_checks.append("out_of_sample")
            reasons.append(f"Out-of-sample validation failed ({len(oos_decisive)} trades, minimum {self.min_oos_sample_size}, OOS Net EV: {oos_ev_r}R, OOS Wilson Lower: {oos_lower}%)")
        if not streak_passed:
            failed_checks.append("loss_streak")
            reasons.append(f"Max consecutive losses ({max_consecutive_losses}) exceeded safety threshold")

        passed = not reasons
        verdict = "APPROVED" if passed else "REJECTED"
        if decisive_trades < effective_min_decisive:
            verdict = "INSUFFICIENT_SAMPLE"
        if incomplete:
            verdict = "INSUFFICIENT_DATA"

        sideways_market_pct = round((sideways_bars_count / max(1, scanned_bars_count)) * 100.0, 1)
        reason_str = (
            f"Time Machine APPROVED: {win_rate}% Win Rate ({wins}W / {losses}L / {breakevens}BE / {timeouts}TO, "
            f"Sideways share: {sideways_market_pct}%, Wilson 95% Lower: {wilson_lower}%), "
            f"Net EV: +{net_ev_r}R (Decisive: +{decisive_ev_r}R), "
            f"Profit Factor: {profit_factor}x, OOS Net EV: {oos_ev_r if oos_ev_r is not None else 'N/A'}R."
            if passed else
            f"Time Machine REJECTED: {'; '.join(reasons)} (Sideways Chop: {sideways_market_pct}%)."
        )

        return {
            "passed": passed,
            "verdict": verdict,
            "failed_checks": failed_checks,
            "sample_size": decisive_trades,
            "total_matches": total_matches,
            "sideways_market_pct": sideways_market_pct,
            "wins": wins,
            "losses": losses,
            "breakevens": breakevens,
            "timeouts": timeouts,
            "win_rate_pct": win_rate,
            "wilson_ci_lower_pct": wilson_lower,
            "expected_value_r": net_ev_r,
            "decisive_expected_value_r": decisive_ev_r,
            "gross_expected_value_r": gross_ev_r,
            "profit_factor": profit_factor,
            "decisive_profit_factor": decisive_profit_factor,
            "sharpe_ratio": sharpe_ratio,
            "sortino_ratio": sortino_ratio,
            "max_drawdown_r": round(max_dd_r, 2),
            "max_consecutive_losses": max_consecutive_losses,
            "recovery_factor": recovery_factor,
            "bootstrap_ci_net_ev": bootstrap_ci_net_ev,
            "replay_scope": "Candle patterns only. Historical order book and news unavailable.",
            "oos_wilson_lower_pct": oos_lower,
            "oos_valid": oos_valid,
            "oos_sample_size": len(oos_decisive),
            "oos_win_rate_pct": oos_win_rate,
            "oos_expected_value_r": oos_ev_r,
            "walk_forward_windows": walk_forward_reports,
            "avg_mae_pct": avg_mae,
            "avg_bars_to_target": avg_bars,
            "symbol": symbol, "side": side, "strategy_id": strategy_name,
            "lookback_days": total_bars / 96,
            "regime": regime, "regime_excluded": excluded,
            "min_decisive": min_required_decisive, "bootstrap_block": block_size,
            "recent_days": _recent_days, "recent_sample_size": recent_n,
            "recent_expected_value_r": recent_ev,
            "risk_cost_rate": costs.risk_rate(entry, sl),
            "taker_rate": costs.taker, "spread_bps": costs.spread * 10000,
            "spread_source": "assumed" if setup.get("spread_pct") is None else "setup",
            "slippage_bps": costs.slippage * 10000,
            "funding_interval_s": costs.interval, "funding_events": events,
            "missing_funding": missing, "funding_mode": "historical" if funding_rates is not None else "unavailable",
            "avg_funding_pct": 100 * sum(m["funding"] for m in matches) / max(total_matches, 1),
            "friction_deducted_pct": 100 * sum(
                m["execution"] + m["funding"] for m in matches) / max(total_matches, 1),
            "minute_bars_used": minute_count, "parent_bars_used": simulated_bars - minute_count,
            "five_m_coverage_pct": round((five_m_confirmed_matches / max(1, total_matches)) * 100.0, 1) if total_matches > 0 else 0.0,
            "ambiguous_cases": ambiguous_cases,
            "reason": reason_str
        }

    def evaluate_candidate_parameters(
        self,
        candidate_params: Dict[str, Any],
        candles_15m: Dict[str, Any],
        candles_1h: Optional[Dict[str, Any]] = None,
        candles_5m: Optional[Dict[str, Any]] = None,
        candles_1m: Optional[Dict[str, Any]] = None,
        symbol: str = "BTCUSD",
        side: str = "buy",
        strategy_name: str = "Institutional_SSL_Sweep"
    ) -> Dict[str, Any]:
        """
        Evaluate candidate parameters on historical candle series for Agent 10 Adaptive Learning.
        Derives simulated entry, stop loss, and take profit from candidate parameters across candles.
        """
        closes = candles_15m.get("c", [])
        if not closes or len(closes) < 60:
            return {
                "passed": False,
                "reason": "INSUFFICIENT_DATA: Minimum 60 candles required for candidate evaluation.",
                "verdict": "REJECTED",
                "sample_size": 0
            }

        current_price = closes[-1]
        target_rr = float(candidate_params.get("target_rr_ratio") or candidate_params.get("rr_ratio") or 2.0)
        atr_mult = float(candidate_params.get("atr_multiplier") or candidate_params.get("sl_atr_mult") or 1.5)

        current_atr = calculate_atr(candles_15m["h"], candles_15m["l"], closes, 14)[-1]
        sl_dist = current_atr * atr_mult
        tp_dist = sl_dist * target_rr

        if side.lower() == "buy":
            sim_entry = current_price
            sim_sl = current_price - sl_dist
            sim_tp = current_price + tp_dist
        else:
            sim_entry = current_price
            sim_sl = current_price + sl_dist
            sim_tp = current_price - tp_dist

        setup = {
            "symbol": symbol,
            "side": side,
            "strategy_name": strategy_name,
            "entry_price": sim_entry,
            "stop_loss_price": sim_sl,
            "take_profit_price": sim_tp,
            "atr_14": current_atr,
        }

        trial = copy(self)
        if "max_holding_bars" in candidate_params:
            trial.max_simulation_bars = max(1, int(candidate_params["max_holding_bars"]))
        res = trial.simulate_setup(setup, candles_15m, candles_1h, candles_5m, candles_1m)
        return res
