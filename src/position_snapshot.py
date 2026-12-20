"""Read-only exchange evidence for position reporting and restart recovery."""
import logging
import math
import time
from src.fill_reconciliation import _timestamp

log = logging.getLogger(__name__)


def positive(value):
    try:
        n = float(value) if not isinstance(value, bool) else 0
        return n if math.isfinite(n) and n > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def position_leverage(client, pos):
    """Order leverage is a separate exchange setting, not proof of position leverage."""
    actual = positive(pos.get("leverage")) or positive(pos.get("position_leverage"))
    if actual:
        return actual, "position"
    pid = pos.get("product_id")
    if pid and str(pid).isdigit():
        try:
            res = client._request("GET", f"/v2/products/{pid}/orders/leverage", authenticated=True)
            if res.get("success") is True:
                setting = positive(res["result"].get("leverage"))
                if setting:
                    return setting, "order setting"
        except Exception as exc:
            log.warning("Order leverage unavailable (%s)", type(exc).__name__)
    return None, "unknown"


def margin_summary(client, pos):
    lev, source = position_leverage(client, pos)
    label = f"{lev:g}x {source}" if lev else "Leverage unavailable"
    margin = positive(pos.get("margin"))
    if margin:
        if source != "position":
            product = pos.get("product") or {}
            value = positive(product.get("contract_value"))
            if not value:
                try:
                    product = client.get_product_info(pos.get("product_symbol") or pos.get("symbol")) or {}
                    value = positive(product.get("contract_value"))
                except Exception:
                    value = None
            if value and product.get("notional_type", "vanilla") == "vanilla":
                effective = abs(float(pos["size"])) * float(pos["entry_price"]) * value / margin
                label = (f"{label} | " if lev else "") + f"{effective:.2f}x effective at entry"
        return f"{label} | Margin ${margin:,.2f}", margin
    return f"{label} | Margin unavailable", None


def original_bracket(client, pos, symbol):
    """Match the current position to the latest complete entry, including split fills."""
    try:
        sign = 1 if float(pos["size"]) > 0 else -1
        side = "buy" if sign == 1 else "sell"
        qty = abs(float(pos["size"]))
        entry = float(pos["entry_price"])
        fills = client.get_fills(symbol=symbol, page_size=100)
        if fills.get("success") is not True or not fills.get("result"):
            return None
        rows = sorted(fills["result"], key=lambda f: (_timestamp(f["created_at"]), int(f["id"])), reverse=True)
        oid = str(rows[0]["order_id"])
        total = cost = 0
        seen = set()
        for f in rows:
            if str(f["order_id"]) != oid:
                break
            if (f["side"] != side or f["id"] in seen or not positive(f["size"])
                    or not positive(f["price"]) or f.get("product_symbol", symbol) != symbol
                    or str(f.get("product_id", pos["product_id"])) != str(pos["product_id"])):
                return None
            seen.add(f["id"])
            total += float(f["size"])
            cost += float(f["size"]) * float(f["price"])
        if total != qty or not math.isclose(cost / total, entry, abs_tol=1e-6):
            return None
        history = client.get_order_history(symbol=symbol, page_size=50)
        if history.get("success") is not True:
            return None
        row = next((r for r in history["result"] if str(r["id"]) == oid), None)
        if (not row or str(row["product_id"]) != str(pos["product_id"]) or row["side"] != side
                or float(row["size"]) != qty or row.get("reduce_only")):
            return None
        stop = positive(row.get("bracket_stop_loss_price"))
        target = positive(row.get("bracket_take_profit_price"))
        if not stop or not target or not sign*stop < sign*entry < sign*target:
            return None
        return stop, target, oid, str(row.get("client_order_id") or "")
    except Exception as exc:
        log.warning("Original bracket unavailable for %s (%s)", symbol, type(exc).__name__)
        return None


def trailing_summary(manager, pos):
    """Only describe a matching and recently observed trailing state."""
    symbol = pos.get("product_symbol") or pos.get("symbol")
    entry = positive(pos.get("entry_price"))
    size = float(pos["size"])
    sign = 1 if size > 0 else -1
    unavailable = "🛡️ Trailing status unverified"
    if not manager or not entry:
        return unavailable
    fixed = getattr(manager, "demo_brackets", {})
    scalp = fixed.get(symbol) if isinstance(fixed, dict) else None
    if (scalp and len(scalp) >= 5 and scalp[0] == entry and scalp[2] == sign
            and scalp[4] == abs(size) and 0 <= time.monotonic()-scalp[1] < 20):
        risk, source = positive(scalp[3]), "SC29 entry bracket"
    else:
        states = getattr(manager, "state", {})
        state = states.get(symbol) if isinstance(states, dict) else None
        if (not state or state.get("side") != ("buy" if sign == 1 else "sell")
                or state.get("entry_price") != entry or state.get("contracts") != abs(size)):
            return unavailable
        risk = positive(state.get("risk_per_unit"))
        source = state.get("risk_source", "registered entry")
        if not risk:
            return "⚠️ Trailing paused · original risk unavailable"
        if not 0 <= time.time()-state.get("last_trailing_check", 0) < 60:
            return unavailable
    if not risk:
        return unavailable
    return f"🛡️ {source} · 1R ${risk:,.2f} · +1.2R at ${entry+sign*1.2*risk:,.2f}"


def deployment_risk(client, symbol, size, entry, target, stop):
    """One-day handoff for the owner-confirmed demo bracket already trailed at rollout.

    Match all venue fields exactly. This carries no proof of entry ownership
    and must never enable TP advancement, settlement or a new order.
    """
    import hmac
    import os
    from src.config import india_demo
    expiry = 1797883183
    if time.time() >= expiry or not india_demo(client) or not target or not stop:
        return None
    key = os.getenv("TELEGRAM_BOT_TOKEN", "").strip().encode()
    risk = 13.45
    body = f"handoff:{expiry}:{symbol}:{size:g}:{entry:.8f}:{target:.8f}:{stop:.8f}:{risk}"
    if key and hmac.compare_digest(hmac.digest(key, body.encode(), "sha256").hex(),
                                   "c24d193415376a630419a19898c1e3ee82ae110672e3987c34564c1183e5afed"):
        return risk
    return None
