"""Price and cost conventions shared by selection, replay and position management."""

from dataclasses import dataclass
import math
import os
import threading

# Shared across scanner, radar, Telegram requests and demo scalp confirmations.
ENTRY_LOCK = threading.Lock()


def approval_expired(trade, now, token=None):
    """Recheck both deadlines before any new exposure, never before protective exits."""
    deadlines = [trade["approval_expiry"]] if "approval_expiry" in trade else []
    if token:
        deadlines.append(token.get("expires_at"))
        if token.get("payload"):
            deadlines.append(token["payload"].get("expires_at"))
    try:
        return any(not math.isfinite(float(t)) or now >= float(t) for t in deadlines)
    except (TypeError, ValueError, OverflowError):
        return True


ROUND_TRIP_COST = 0.0016
MIN_NET_EV = 0.05
MIN_PROFIT_FACTOR = 1.10
DEFAULT_REWARD_RISK = 2.0


def target_at_rr(entry, stop, side, ratio=DEFAULT_REWARD_RISK):
    """Calculate a target from the actual entry and protective stop."""
    entry, stop, ratio = float(entry), float(stop), float(ratio)
    if (side not in ("buy", "sell") or not all(math.isfinite(x) and x > 0 for x in (entry, stop, ratio))
            or not (stop < entry if side == "buy" else stop > entry)):
        raise ValueError("Invalid entry, stop or reward/risk ratio")
    target = entry + (1 if side == "buy" else -1) * ratio * abs(entry - stop)
    if not math.isfinite(target) or target <= 0:
        raise ValueError("Invalid take-profit price")
    return target


# Fallback India product snapshots, full spread and one-way slippage in bps.
# Spread and impact are modeling assumptions when historical quotes are absent.
# symbol: (contract value, taker fraction, funding seconds, spread bps, slip bps)
PRODUCTS = {
    "BTCUSD": (0.001, 0.0005, 28800, 1, 2),
    "ETHUSD": (0.01, 0.0005, 28800, 2, 2),
    "SOLUSD": (1.0, 0.0005, 28800, 4, 3),
    "PAXGUSD": (0.001, 0.0001, 14400, 3, 3),
}


@dataclass(frozen=True)
class ExecutionCosts:
    contract_value: float
    taker: float
    interval: int
    spread: float
    slippage: float

    @property
    def leg(self):
        return self.taker * 1.18 + self.spread / 2 + self.slippage

    def round_trip(self, entry, exit_price):
        return self.leg * (1 + exit_price / entry)

    def risk_rate(self, entry, stop):
        return max(ROUND_TRIP_COST, self.round_trip(entry, stop))


def execution_costs(symbol, spread_pct=None, product=None):
    symbol = symbol.upper()
    product = product or {}
    value, fee, seconds, spread, slip = PRODUCTS.get(symbol, (1, 0.0005, 28800, 5, 5))
    if product.get("notional_type", "vanilla") != "vanilla":
        raise ValueError("Replay requires a linear product")
    value = float(product.get("contract_value", value))
    fee = float(product.get("taker_commission_rate", fee))
    interval = int((product.get("product_specs") or {}).get("rate_exchange_interval", seconds))
    spread = (float(spread_pct) / 100 if spread_pct is not None else
              float(os.getenv(f"TM_{symbol}_SPREAD_BPS", spread)) / 10000)
    slip = float(os.getenv(f"TM_{symbol}_SLIPPAGE_BPS", slip)) / 10000
    if (not all(math.isfinite(x) for x in (value, fee, spread, slip)) or value <= 0
            or not all(0 <= x < 1 for x in (fee, spread, slip))
            or interval <= 0 or interval % 3600 or 86400 % interval):
        raise ValueError("Invalid fee, spread, slippage or funding interval")
    return ExecutionCosts(value, fee, interval, spread, slip)


def reserved_cost(trade):
    rate = float(trade.get("risk_cost_rate", ROUND_TRIP_COST))
    return max(ROUND_TRIP_COST, rate) if math.isfinite(rate) else math.inf


def trailing_levels(current_r, stage, entry, risk, volatile=False, cost_rate=ROUND_TRIP_COST):
    """Return the next stop in initial risk units. The target stays fixed."""
    if current_r >= 4.7:
        return 5, max(3.75 if volatile else 4.0, current_r - (0.75 if volatile else 0.55)), None
    if stage < 4 and current_r >= 3.7:
        return 4, 2.75 if volatile else 3.0, None
    if stage < 3 and current_r >= 2.7:
        return 3, 1.75 if volatile else 2.0, None
    if stage < 2 and current_r >= 1.6:
        return 2, 0.40 if volatile else 0.60, None
    if stage < 1 and current_r >= 1.2:
        return 1, -0.15 if volatile else min(0.35, max(0.15, entry * cost_rate / risk)), None
    return stage, None, None


def current_trend(snapshot, now):
    """Check the last completed bars without mixing in a still-forming candle."""
    try:
        if any(snapshot.get(tf) not in ("BULLISH", "BEARISH", "NEUTRAL")
               for tf in ("15m", "1h", "4h")):
            return False
        closes = snapshot["closes"]
        for period in (900, 3600, 14400):
            end = closes.get(period, closes.get(str(period)))
            if end != now - now % period:
                return False
        return True
    except (KeyError, AttributeError, TypeError, ValueError):
        return False


def trend_warning(snapshot, side, now, *, scalp=False, sideways=False, adding=False):
    """Return the reason to defer an entry, or None. Neutral is an observed reading."""
    if not current_trend(snapshot, now):
        return "TREND_DATA_UNAVAILABLE_OR_STALE"
    if side not in ("buy", "sell"):
        return "INVALID_DIRECTION"
    aligned, opposite = ("BULLISH", "BEARISH") if side == "buy" else ("BEARISH", "BULLISH")
    higher = (snapshot["1h"], snapshot["4h"])
    if scalp and sideways and not adding:
        # The separate 5m detector must still confirm rejection of the range edge.
        if (*higher, snapshot["15m"]).count(opposite) >= 2:
            return "RANGE_TREND_CONFLICT"
        return None
    if scalp and not adding and snapshot["15m"] == aligned and aligned in higher:
        # A fast continuation can lead one lagging higher timeframe.
        return None
    if opposite in higher:
        return "HIGHER_TIMEFRAME_CONFLICT"
    if scalp and aligned not in (*higher, snapshot["15m"]):
        return "SCALP_TREND_UNCONFIRMED"
    return None
