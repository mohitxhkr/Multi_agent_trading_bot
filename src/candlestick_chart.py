"""
Institutional Dark-Theme Candlestick Chart Generator for Delta Exchange.
Renders high-resolution candlestick charts overlaid with:
  - Breakout Resistance Ceilings (Green dashed line + badge)
  - Breakdown Support Floors (Red dashed line + badge)
  - Current Mark Price (Yellow solid line + badge)
  - Session VWAP (Cyan dotted line)
  - 21 EMA & 50 EMA Trend Ribbons
  - Trading Volume Subplot
"""

import os
import sys
import tempfile
from typing import Dict, Any, Optional, List
from datetime import datetime, timezone, timedelta

# Set headless Matplotlib configuration directory before importing
os.environ["MPLCONFIGDIR"] = os.path.join(tempfile.gettempdir(), "delta_mpl")
# pyrefly: ignore[missing-import]
import matplotlib
matplotlib.use("Agg")
# pyrefly: ignore[missing-import]
import matplotlib.pyplot as plt
# pyrefly: ignore[missing-import]
import matplotlib.patches as patches
# pyrefly: ignore[missing-import]
import matplotlib.lines as mlines
# pyrefly: ignore[missing-import]
from matplotlib.gridspec import GridSpec

# Windows UTF-8 configuration
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

CHARTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "charts")
os.makedirs(CHARTS_DIR, exist_ok=True)


def calculate_ema_series(prices: List[float], period: int) -> List[float]:
    """Calculate EMA series for plotting."""
    if len(prices) < period:
        return [prices[-1]] * len(prices)
    k = 2.0 / (period + 1)
    ema = [sum(prices[:period]) / period]
    for p in prices[period:]:
        ema.append(p * k + ema[-1] * (1.0 - k))
    # Pad beginning
    pad = [ema[0]] * (len(prices) - len(ema))
    return pad + ema


def generate_candlestick_chart(
    candles: Dict[str, Any],
    symbol: str,
    key_levels: Optional[Dict[str, Any]] = None,
    output_path: Optional[str] = None,
    max_bars: int = 50,
    timeframe_label: str = "15m"
) -> str:
    """
    Generate an institutional dark-theme candlestick chart and save to disk.

    Args:
        candles: Delta candle dict with 'o', 'h', 'l', 'c', 'v', 't'
        symbol: Asset symbol (e.g. BTCUSD, ETHUSD, XAUUSD)
        key_levels: Dict containing breakout_level, breakdown_level, vwap_price, etc.
        output_path: Optional custom file path to save PNG
        max_bars: Number of recent candles to render (default 50)
        timeframe_label: Chart resolution label for header (e.g. '15m' or '1H')

    Returns:
        Absolute file path of generated PNG chart
    """
    highs = candles.get("h", [])
    lows = candles.get("l", [])
    opens = candles.get("o", [])
    closes = candles.get("c", [])
    volumes = candles.get("v", [])
    timestamps = candles.get("t", [])

    n = len(closes)
    if n < 5:
        raise ValueError(f"Insufficient candles for {symbol} (only {n} bars available)")

    # Slice to most recent bars
    slice_idx = max(0, n - max_bars)
    h_s = [float(x) for x in highs[slice_idx:]]
    l_s = [float(x) for x in lows[slice_idx:]]
    o_s = [float(x) for x in opens[slice_idx:]]
    c_s = [float(x) for x in closes[slice_idx:]]
    v_s = [float(x) for x in volumes[slice_idx:]] if volumes else [1.0] * len(c_s)
    t_s = timestamps[slice_idx:] if timestamps else []

    bars_count = len(c_s)
    indices = list(range(bars_count))

    current_price = c_s[-1]
    ema21 = calculate_ema_series(c_s, min(21, bars_count))
    ema50 = calculate_ema_series(c_s, min(50, bars_count))

    # Extract Key Levels & Pre-Trade Action Plans
    kl = key_levels or {}
    breakout_level = float(kl.get("breakout_level") or 0.0)
    breakdown_level = float(kl.get("breakdown_level") or 0.0)
    vwap_price = float(kl.get("vwap_price") or 0.0)
    status_label = kl.get("status_label", "MARKET SCAN")
    bo_plan = kl.get("bullish_breakout_plan", {})
    bd_plan = kl.get("bearish_breakdown_plan", {})
    bullish_tp = float(bo_plan.get("take_profit_price") or 0.0)
    bullish_sl = float(bo_plan.get("stop_loss_price") or 0.0)
    bearish_tp = float(bd_plan.get("take_profit_price") or 0.0)
    bearish_sl = float(bd_plan.get("stop_loss_price") or 0.0)

    # Dark Theme Palette
    BG_COLOR = "#0F141C"        # Deep charcoal slate
    PANEL_COLOR = "#161D27"     # Card panel background
    GRID_COLOR = "#222D3D"      # Subtle grid lines
    TEXT_COLOR = "#E2E8F0"      # Off-white text
    MUTED_TEXT = "#8899A6"      # Muted grey
    BULL_COLOR = "#00C853"      # Emerald green
    BEAR_COLOR = "#FF3D00"      # Crimson red
    BREAKOUT_COLOR = "#00E676"  # Bright neon green
    BREAKDOWN_COLOR = "#FF1744" # Bright neon red
    MARK_COLOR = "#FFD600"      # Vivid gold
    VWAP_COLOR = "#00E5FF"      # Electric cyan

    # Create figure with 2 subplots (Price 80%, Volume 20%)
    fig = plt.figure(figsize=(12, 7), facecolor=BG_COLOR, dpi=150)
    gs = GridSpec(nrows=4, ncols=1, figure=fig, hspace=0.08)
    ax_price = fig.add_subplot(gs[0:3, 0])
    ax_vol = fig.add_subplot(gs[3, 0], sharex=ax_price)

    ax_price.set_facecolor(PANEL_COLOR)
    ax_vol.set_facecolor(PANEL_COLOR)

    # Plot Candlesticks
    candle_width = 0.55
    wick_width = 1.2

    for i in range(bars_count):
        o = o_s[i]
        c = c_s[i]
        h = h_s[i]
        l = l_s[i]
        is_bullish = c >= o
        color = BULL_COLOR if is_bullish else BEAR_COLOR

        # Upper & Lower Wicks
        ax_price.plot([i, i], [l, h], color=color, linewidth=wick_width, zorder=2)

        # Candle Body
        body_bottom = min(o, c)
        body_height = max(abs(c - o), current_price * 0.0004)  # Ensure non-zero height for dojis
        rect = patches.Rectangle(
            (i - candle_width / 2.0, body_bottom),
            candle_width,
            body_height,
            facecolor=color,
            edgecolor=color,
            linewidth=1.0,
            zorder=3
        )
        ax_price.add_patch(rect)

        # Volume Bar
        ax_vol.bar(i, v_s[i], color=color, width=candle_width, alpha=0.6, zorder=2)

    # Plot EMA lines
    ax_price.plot(indices, ema21, color="#FFA726", linewidth=1.3, label="EMA 21", alpha=0.85, zorder=4)
    ax_price.plot(indices, ema50, color="#AB47BC", linewidth=1.3, label="EMA 50", alpha=0.85, zorder=4)

    # Plot VWAP if valid
    if vwap_price > 0:
        ax_price.axhline(vwap_price, color=VWAP_COLOR, linestyle=":", linewidth=1.4, alpha=0.85, zorder=4)
        ax_price.text(
            bars_count - 1.5, vwap_price, f" VWAP ${vwap_price:,.2f} ",
            color=VWAP_COLOR, fontsize=8, ha="right", verticalalignment="center",
            bbox=dict(boxstyle="square,pad=0.2", facecolor=PANEL_COLOR, edgecolor=VWAP_COLOR, alpha=0.85),
            zorder=6
        )

    # Plot Active Institutional Order Block (OB) Zones if provided
    ob_info = kl.get("order_blocks") or {}
    bull_ob = ob_info.get("nearest_bullish_ob")
    bear_ob = ob_info.get("nearest_bearish_ob")
    if isinstance(bull_ob, dict) and float(bull_ob.get("high") or 0) > float(bull_ob.get("low") or 0) > 0:
        ob_l, ob_h = float(bull_ob["low"]), float(bull_ob["high"])
        ax_price.axhspan(ob_l, ob_h, color="#00BFA5", alpha=0.12, zorder=2)
        ax_price.text(
            1.0, ob_l, f" 🧱 BULLISH OB [${ob_l:,.2f}-${ob_h:,.2f}] ",
            color="#00BFA5", fontsize=7.5, fontweight="bold", va="bottom",
            bbox=dict(boxstyle="square,pad=0.15", facecolor=PANEL_COLOR, edgecolor="#00BFA5", alpha=0.85),
            zorder=5
        )
    if isinstance(bear_ob, dict) and float(bear_ob.get("high") or 0) > float(bear_ob.get("low") or 0) > 0:
        ob_l, ob_h = float(bear_ob["low"]), float(bear_ob["high"])
        ax_price.axhspan(ob_l, ob_h, color="#FF6D00", alpha=0.12, zorder=2)
        ax_price.text(
            1.0, ob_h, f" 🧱 BEARISH OB [${ob_l:,.2f}-${ob_h:,.2f}] ",
            color="#FF6D00", fontsize=7.5, fontweight="bold", va="top",
            bbox=dict(boxstyle="square,pad=0.15", facecolor=PANEL_COLOR, edgecolor="#FF6D00", alpha=0.85),
            zorder=5
        )

    # Plot Institutional Area of Interest (AOI) Zones if provided
    aoi_info = kl.get("area_of_interest") or {}
    dem_aoi = aoi_info.get("nearest_demand_aoi")
    sup_aoi = aoi_info.get("nearest_supply_aoi")
    if isinstance(dem_aoi, dict) and float(dem_aoi.get("high") or 0) > float(dem_aoi.get("low") or 0) > 0:
        al, ah = float(dem_aoi["low"]), float(dem_aoi["high"])
        ax_price.axhspan(al, ah, color="#29B6F6", alpha=0.09, zorder=1)
    if isinstance(sup_aoi, dict) and float(sup_aoi.get("high") or 0) > float(sup_aoi.get("low") or 0) > 0:
        al, ah = float(sup_aoi["low"]), float(sup_aoi["high"])
        ax_price.axhspan(al, ah, color="#AB47BC", alpha=0.09, zorder=1)

    # Plot Consolidation Box Theory Bounds if provided
    box_info = kl.get("box_theory") or {}
    if box_info.get("box_detected") and float(box_info.get("box_high") or 0) > float(box_info.get("box_low") or 0) > 0:
        bh, bl = float(box_info["box_high"]), float(box_info["box_low"])
        ax_price.axhspan(bl, bh, color="#FFD54F", alpha=0.06, zorder=1)
        ax_price.axhline(bh, color="#FFD54F", linestyle="-.", linewidth=0.9, alpha=0.55, zorder=3)
        ax_price.axhline(bl, color="#FFD54F", linestyle="-.", linewidth=0.9, alpha=0.55, zorder=3)

    # Plot Candlestick Footprint Absorption / Imbalance Marker & Badge
    fp_info = kl.get("candlestick_footprints") or {}
    fp_sig = str(fp_info.get("signal") or "NEUTRAL")
    if fp_sig != "NEUTRAL" and bars_count > 0:
        last_idx = bars_count - 1
        is_bull_fp = "BULLISH" in fp_sig
        fp_color = "#00E676" if is_bull_fp else "#FF5252"
        fp_y = lows[-1] if is_bull_fp else highs[-1]
        fp_marker = "^" if is_bull_fp else "v"
        ax_price.scatter(
            [last_idx], [fp_y], color=fp_color, marker=fp_marker, s=70, zorder=9
        )
        fp_delta = float(fp_info.get("delta_pct") or 0.0)
        fp_vol_r = float(fp_info.get("vol_ratio") or 1.0)
        ax_price.text(
            0.015, 0.04,
            f" FP: {fp_sig} | Delta {fp_delta:+.0f}% | Vol {fp_vol_r:.1f}x ",
            transform=ax_price.transAxes,
            color=fp_color, fontsize=7.8, fontweight="bold", ha="left", va="bottom",
            bbox=dict(boxstyle="round,pad=0.25", facecolor=PANEL_COLOR, edgecolor=fp_color, alpha=0.90),
            zorder=8
        )

    # Determine Directional Bias Badge (LONG / UP vs SHORT / DOWN)
    prox_status = kl.get("proximity_status", "")
    if "BREAKOUT" in str(status_label).upper() or prox_status == "TESTING_BREAKOUT":
        bias_text = "[PRE-TRADE INDICATION: UP]  ▲  GO LONG (BREAKOUT IMMINENT)"
        bias_bg = "#00C853"
        bias_fg = "#FFFFFF"
    elif "BREAKDOWN" in str(status_label).upper() or prox_status == "TESTING_BREAKDOWN":
        bias_text = "[PRE-TRADE INDICATION: DOWN]  ▼  GO SHORT (BREAKDOWN IMMINENT)"
        bias_bg = "#D50000"
        bias_fg = "#FFFFFF"
    else:
        bias_text = "[PRE-TRADE RADAR]  ▲ LONG ABOVE BREAKOUT  |  ▼ SHORT BELOW BREAKDOWN"
        bias_bg = "#1E293B"
        bias_fg = "#94A3B8"

    ax_price.text(
        0.5, 0.94, f"  {bias_text}  ",
        transform=ax_price.transAxes,
        color=bias_fg, fontsize=9.0, fontweight="bold", ha="center", va="top",
        bbox=dict(boxstyle="round,pad=0.35", facecolor=bias_bg, edgecolor="none", alpha=0.95),
        zorder=8
    )

    # Plot Breakout Level (LONG / UP Trigger)
    if breakout_level > 0:
        dist_bo = ((breakout_level - current_price) / current_price) * 100.0
        ax_price.axhline(breakout_level, color=BREAKOUT_COLOR, linestyle="--", linewidth=1.8, alpha=0.9, zorder=5)
        ax_price.text(
            1.0, breakout_level, f" ▲ BREAKOUT LEVEL: ${breakout_level:,.2f} (+{dist_bo:.2f}%) ➔ GO LONG (UP) ",
            color="#FFFFFF", fontsize=9, fontweight="bold", verticalalignment="bottom",
            bbox=dict(boxstyle="round,pad=0.3", facecolor="#00A844", edgecolor=BREAKOUT_COLOR, linewidth=1.2, alpha=0.95),
            zorder=6
        )

        # Plot Bullish Take-Profit (Target) if available
        if bullish_tp > 0:
            ax_price.axhline(bullish_tp, color="#00E676", linestyle=":", linewidth=1.2, alpha=0.75, zorder=4)
            ax_price.text(
                bars_count - 1.5, bullish_tp, f" [TP] LONG TARGET ${bullish_tp:,.2f} ",
                color="#00E676", fontsize=8, fontweight="bold", ha="right", verticalalignment="center",
                bbox=dict(boxstyle="square,pad=0.2", facecolor=PANEL_COLOR, edgecolor="#00E676", alpha=0.85),
                zorder=6
            )

    # Plot Breakdown Level (SHORT / DOWN Trigger)
    if breakdown_level > 0:
        dist_bd = ((current_price - breakdown_level) / current_price) * 100.0
        ax_price.axhline(breakdown_level, color=BREAKDOWN_COLOR, linestyle="--", linewidth=1.8, alpha=0.9, zorder=5)
        ax_price.text(
            1.0, breakdown_level, f" ▼ BREAKDOWN LEVEL: ${breakdown_level:,.2f} (-{dist_bd:.2f}%) ➔ GO SHORT (DOWN) ",
            color="#FFFFFF", fontsize=9, fontweight="bold", verticalalignment="top",
            bbox=dict(boxstyle="round,pad=0.3", facecolor="#C62828", edgecolor=BREAKDOWN_COLOR, linewidth=1.2, alpha=0.95),
            zorder=6
        )

        # Plot Bearish Take-Profit (Target) if available
        if bearish_tp > 0:
            ax_price.axhline(bearish_tp, color="#FF1744", linestyle=":", linewidth=1.2, alpha=0.75, zorder=4)
            ax_price.text(
                bars_count - 1.5, bearish_tp, f" [TP] SHORT TARGET ${bearish_tp:,.2f} ",
                color="#FF1744", fontsize=8, fontweight="bold", ha="right", verticalalignment="center",
                bbox=dict(boxstyle="square,pad=0.2", facecolor=PANEL_COLOR, edgecolor="#FF1744", alpha=0.85),
                zorder=6
            )

    # Plot TradingView-Style Long / Short Position Projection Box
    pos_proj = kl.get("position_projection") or {}
    proj_entry = float(pos_proj.get("entry") or 0.0)
    proj_sl = float(pos_proj.get("sl") or 0.0)
    proj_tp = float(pos_proj.get("tp") or 0.0)
    proj_side = str(pos_proj.get("side") or "").lower()

    # Auto-derive projection from active/closest breakout or breakdown plan when not explicitly supplied
    if not (proj_entry > 0 and proj_sl > 0 and proj_tp > 0 and proj_side in ("buy", "long", "sell", "short")):
        has_bo = breakout_level > 0 and bullish_sl > 0 and bullish_tp > 0
        has_bd = breakdown_level > 0 and bearish_sl > 0 and bearish_tp > 0
        prox_upper = str(prox_status or status_label).upper()
        if has_bd and ("BREAKDOWN" in prox_upper or "DOWN" in prox_upper or "SHORT" in prox_upper or "SELL" in prox_upper):
            proj_entry, proj_sl, proj_tp, proj_side = breakdown_level, bearish_sl, bearish_tp, "sell"
        elif has_bo and ("BREAKOUT" in prox_upper or "UP" in prox_upper or "LONG" in prox_upper or "BUY" in prox_upper):
            proj_entry, proj_sl, proj_tp, proj_side = breakout_level, bullish_sl, bullish_tp, "buy"
        elif has_bo and has_bd:
            if abs(current_price - breakdown_level) < abs(breakout_level - current_price):
                proj_entry, proj_sl, proj_tp, proj_side = breakdown_level, bearish_sl, bearish_tp, "sell"
            else:
                proj_entry, proj_sl, proj_tp, proj_side = breakout_level, bullish_sl, bullish_tp, "buy"
        elif has_bo:
            proj_entry, proj_sl, proj_tp, proj_side = breakout_level, bullish_sl, bullish_tp, "buy"
        elif has_bd:
            proj_entry, proj_sl, proj_tp, proj_side = breakdown_level, bearish_sl, bearish_tp, "sell"

    has_pos_proj = proj_entry > 0 and proj_sl > 0 and proj_tp > 0 and proj_side in ("buy", "long", "sell", "short")
    if has_pos_proj:
        is_long_proj = proj_side in ("buy", "long")
        proj_x0 = bars_count + 0.3
        proj_w = 9.5
        risk_d = abs(proj_entry - proj_sl)
        rew_d = abs(proj_tp - proj_entry)
        proj_rr = float(pos_proj.get("rr") or (rew_d / risk_d if risk_d > 0 else 2.0))
        tp_pct = (rew_d / proj_entry) * 100.0
        sl_pct = (risk_d / proj_entry) * 100.0

        # Reward Zone (Green Shaded Box: Entry -> TP)
        rew_y0 = min(proj_entry, proj_tp)
        rew_h = abs(proj_tp - proj_entry)
        rew_rect = patches.Rectangle(
            (proj_x0, rew_y0), proj_w, rew_h,
            facecolor="#00C853", edgecolor="#00E676", linewidth=1.2, alpha=0.24, zorder=4
        )
        ax_price.add_patch(rew_rect)
        ax_price.text(
            proj_x0 + proj_w / 2.0, rew_y0 + rew_h / 2.0,
            f"TARGET ${proj_tp:,.2f}\n(+{tp_pct:.2f}% · 1:{proj_rr:.1f} R:R)",
            color="#00E676", fontsize=7.8, fontweight="bold", ha="center", va="center", zorder=8
        )

        # Risk Zone (Red Shaded Box: Entry -> SL)
        risk_y0 = min(proj_entry, proj_sl)
        risk_h = abs(proj_entry - proj_sl)
        risk_rect = patches.Rectangle(
            (proj_x0, risk_y0), proj_w, risk_h,
            facecolor="#FF3D00", edgecolor="#FF1744", linewidth=1.2, alpha=0.24, zorder=4
        )
        ax_price.add_patch(risk_rect)
        ax_price.text(
            proj_x0 + proj_w / 2.0, risk_y0 + risk_h / 2.0,
            f"STOP ${proj_sl:,.2f}\n(-{sl_pct:.2f}%)",
            color="#FF8A80", fontsize=7.8, fontweight="bold", ha="center", va="center", zorder=8
        )

        # Entry Divider Line
        ax_price.plot(
            [proj_x0, proj_x0 + proj_w], [proj_entry, proj_entry],
            color="#FFFFFF", linewidth=1.6, linestyle="-", zorder=6
        )
        dir_lbl = "LONG PROJECTION" if is_long_proj else "SHORT PROJECTION"
        ax_price.text(
            proj_x0 + proj_w / 2.0, proj_entry,
            f" {dir_lbl} @ ${proj_entry:,.2f} ",
            color="#0F141C", fontsize=7.5, fontweight="bold", ha="center", va="center",
            bbox=dict(boxstyle="round,pad=0.2", facecolor="#FFFFFF", edgecolor="none", alpha=0.92),
            zorder=9
        )

    # Plot Current Mark Price Line
    ax_price.axhline(current_price, color=MARK_COLOR, linestyle="-", linewidth=1.2, alpha=0.75, zorder=4)
    ax_price.text(
        bars_count - 2.0, current_price, f" ● MARK ${current_price:,.2f} ",
        color="#000000", fontsize=8.5, fontweight="bold", ha="right", verticalalignment="center",
        bbox=dict(boxstyle="round,pad=0.25", facecolor=MARK_COLOR, edgecolor="none"),
        zorder=7
    )

    # Formatting Price Axis
    y_min = min(l_s)
    y_max = max(h_s)
    if breakout_level > 0:
        y_max = max(y_max, breakout_level * 1.002)
    if breakdown_level > 0:
        y_min = min(y_min, breakdown_level * 0.998)
    if bullish_tp > 0:
        y_max = max(y_max, bullish_tp * 1.002)
    if bearish_tp > 0:
        y_min = min(y_min, bearish_tp * 0.998)
    if has_pos_proj:
        y_min = min(y_min, proj_sl * 0.998, proj_tp * 0.998)
        y_max = max(y_max, proj_sl * 1.002, proj_tp * 1.002)
    padding = (y_max - y_min) * 0.10
    ax_price.set_ylim(y_min - padding, y_max + padding)
    ax_price.set_xlim(-1, bars_count + (11.5 if has_pos_proj else 9))  # Extra right space for projection box & level labels

    # Directional Arrows on the Right Side (only when no projection box occupies the right margin)
    if not has_pos_proj:
        arrow_x = bars_count + 3.5
        if breakout_level > 0:
            ax_price.annotate(
                "▲ UP\n(LONG)",
                xy=(arrow_x, breakout_level),
                xytext=(arrow_x, min(y_max - padding * 0.2, breakout_level + (y_max - y_min) * 0.14)),
                arrowprops=dict(facecolor="#00E676", edgecolor="#00E676", width=2.5, headwidth=8, headlength=7, shrink=0.08),
                color="#00E676", fontsize=8.5, fontweight="bold", ha="center", va="bottom", zorder=7
            )
        if breakdown_level > 0:
            ax_price.annotate(
                "▼ DOWN\n(SHORT)",
                xy=(arrow_x, breakdown_level),
                xytext=(arrow_x, max(y_min + padding * 0.2, breakdown_level - (y_max - y_min) * 0.14)),
                arrowprops=dict(facecolor="#FF1744", edgecolor="#FF1744", width=2.5, headwidth=8, headlength=7, shrink=0.08),
                color="#FF1744", fontsize=8.5, fontweight="bold", ha="center", va="top", zorder=7
            )

    # Grid & Spines
    for ax in [ax_price, ax_vol]:
        ax.grid(True, color=GRID_COLOR, linestyle="--", linewidth=0.6, alpha=0.7)
        for spine in ax.spines.values():
            spine.set_color(GRID_COLOR)
        ax.tick_params(colors=MUTED_TEXT, labelsize=8)

    plt.setp(ax_price.get_xticklabels(), visible=False)

    # Format Volume Y-axis
    ax_vol.set_ylim(0, max(v_s) * 2.5 if v_s else 100)
    ax_vol.set_ylabel("VOL", color=MUTED_TEXT, fontsize=8, fontweight="bold")
    ax_vol.yaxis.set_label_position("right")
    ax_vol.yaxis.tick_right()

    # Format Price Y-axis
    ax_price.yaxis.set_label_position("right")
    ax_price.yaxis.tick_right()
    ax_price.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, p: f"${x:,.2f}" if x >= 1 else f"${x:,.4f}"))

    # Time X-axis labels
    if t_s:
        step = max(1, bars_count // 7)
        xticks = list(range(0, bars_count, step))
        xtick_labels = []
        ist_zone = timezone(timedelta(hours=5, minutes=30))
        for idx in xticks:
            ts = t_s[idx]
            dt = datetime.fromtimestamp(ts, tz=ist_zone)
            xtick_labels.append(dt.strftime("%H:%M"))
        ax_vol.set_xticks(xticks)
        ax_vol.set_xticklabels(xtick_labels, color=MUTED_TEXT, fontsize=8)

    # Header Titles
    sym_title = f"{symbol} (GOLD)" if "XAU" in symbol else symbol
    fig.suptitle(
        f"DELTA MULTI-AGENT QUANT SYSTEM  ·  {sym_title} ({timeframe_label.upper()})",
        color=TEXT_COLOR, fontsize=13, fontweight="bold", x=0.12, y=0.96, horizontalalignment="left"
    )

    now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %Y, %I:%M %p IST")
    ax_price.set_title(
        f"Mark: ${current_price:,.2f}  |  Status: {status_label}  |  Generated: {now_ist}",
        color=MUTED_TEXT, fontsize=9, loc="left", pad=10
    )

    # Watermark Footer
    fig.text(
        0.5, 0.02,
        "⚡ Automated Real-Time Microstructure & Order Flow Engine  ·  Delta Exchange",
        color=MUTED_TEXT, fontsize=7.5, ha="center", alpha=0.6
    )

    # Determine Output Path
    if not output_path:
        output_path = os.path.join(CHARTS_DIR, f"{symbol.lower()}_candlestick_{timeframe_label}.png")

    fig.savefig(output_path, facecolor=BG_COLOR, edgecolor="none", bbox_inches="tight", dpi=150)
    plt.close(fig)

    return os.path.abspath(output_path)

