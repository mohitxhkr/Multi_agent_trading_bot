"""Classic HTML trade alerts. Only pass confirmed exchange levels."""
from src.trade_policy import ROUND_TRIP_COST

LINE = "━━━━━━━━━━━━━━━━━━━━━━"


def card(title, symbol, side, *lines):
    direction = "🟢 LONG" if side == "buy" else "🔴 SHORT"
    return "\n".join([title, LINE, f"• <b>Asset:</b> <code>{symbol}</code> {direction}", *lines, LINE])


def trailing_cards(symbol, side, entry, stop, target, risk, mark, volatile, stage,
                   cost_rate=ROUND_TRIP_COST):
    sign = 1 if side == "buy" else -1
    lock = sign*(stop-entry)
    badge = " 🌪️ [VOLATILITY BUFFER ACTIVE]" if volatile else ""
    mode = "🌪️ Volatility Buffer Mode" if volatile else "🛡️ Normal Market Mode"
    if volatile is None:
        mode = "Exchange update"
    if stage >= 6:
        header = "🏆 <b>[1:5+ RUNNER TRAILING — MAXIMIZING PROFIT]</b>"
    elif stage >= 3:
        icon = {3: "🔒", 4: "💰", 5: "🚀"}[stage]
        header = f"{icon} <b>[1:{stage-1} ACHIEVED → LOCKED {lock/risk:+.2f}R]</b>"
    elif stage == 1 and volatile:
        header = "🛡️ <b>[VOLATILITY BREATHING CUSHION]</b>"
    elif stage == 1 and lock >= entry*cost_rate:
        header = "🛡️ <b>[FEE-SHIELDED BREAKEVEN ACTIVE]</b>"
    elif stage == 1:
        header = "🛡️ <b>[BREAKEVEN SHIELD ACTIVE — BEFORE COSTS]</b>"
    else:
        header = "🔒 <b>[TRAILING STOP ACTIVE]</b>"
    profit = []
    if mark and risk > 0:
        profit.append(f"• <b>Current Profit:</b> {sign*(mark-entry)/risk:+.2f}R (Mark: <code>${mark:,.2f}</code>)")
    levels = [f"• <b>New Trailing SL:</b> <code>${stop:,.2f}</code>"]
    if risk > 0:
        levels[0] += f" ({lock/risk:+.2f}R before costs)"
    if target:
        levels.append(f"• <b>Target TP:</b> <code>${target:,.2f}</code>")
    owner = card(header+badge, symbol, side, *profit, *levels)
    public = card("📢 <b>[TRAILING SL UPDATE — MOVE YOUR STOP LOSS]</b>", symbol, side,
                  f"• <b>Market Mode:</b> {mode}", *profit, *levels)
    return owner, public + "\n💡 <i>Execution venue · read only</i>"


def target_card(symbol, side, stop, target):
    return card("🎯 <b>[TAKE PROFIT EXTENDED]</b>", symbol, side,
                f"• <b>Stop Loss:</b> <code>${stop:,.2f}</code>",
                f"• <b>Take Profit:</b> <code>${target:,.2f}</code>")


def exit_card(symbol, side, reason, price, *details):
    return card("🏁 <b>[POSITION CLOSED]</b>", symbol, side, f"• <b>Exit:</b> {reason}",
                f"• <b>Exit Price:</b> <code>${price:,.2f}</code>", *details)
