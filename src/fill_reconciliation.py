"""Match one complete linear USD trade to its exchange fills before learning."""

from datetime import datetime
import math


def _timestamp(value):
    try:
        ts = float(value)
    except ValueError:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    if not math.isfinite(ts) or ts <= 0:
        raise ValueError("Invalid fill time")
    while ts > 1e11:
        ts /= 1000
    return ts


def reconcile_exit(client, symbol, state):
    """Return None when ownership, quantity or costs cannot be confirmed."""
    orders = set(state.get("entry_order_ids") or [])
    if not orders:
        return None
    expected = int(state["opened_contracts"])
    value = float(state["contract_value"])
    if expected <= 0 or not math.isfinite(value) or value <= 0:
        return None
    response = client.get_fills(symbol=symbol, page_size=100)
    if not response.get("success"):
        return None
    fills = {}
    for f in response["result"]:
        sym = f.get("product_symbol") or (f.get("product") or {}).get("symbol")
        if sym != symbol:
            continue
        fid = f.get("id")
        if fid is None or (fid in fills and fills[fid] != f):
            return None
        fills[fid] = f
    rows = sorted(fills.values(), key=lambda f: _timestamp(f["created_at"]))
    entry_side = state["side"]
    exit_side = "sell" if entry_side == "buy" else "buy"
    opened = closed = fees = entry_total = exit_total = 0.0
    seen = set()
    start = None
    for f in rows:
        oid = str(f["order_id"])
        if start is None:
            if oid not in orders:
                continue
            start = _timestamp(f["created_at"])
        price, qty = float(f["price"]), float(f["size"])
        meta = f.get("meta_data") or {}
        fee = float(meta.get("total_commission_in_settling_asset") or f["commission"])
        fee += float(meta.get("total_liquidation_fee_in_settling_asset") or 0)
        if not all(math.isfinite(x) for x in (price, qty, fee)) or min(price, qty) <= 0:
            return None
        if f.get("settling_asset_symbol") not in (None, "USD", "USDT"):
            return None
        fees += fee
        if f["side"] == entry_side and oid in orders:
            opened += qty
            entry_total += qty * price
            seen.add(oid)
        elif f["side"] == exit_side and oid not in orders:
            closed += qty
            exit_total += qty * price
        else:
            return None
        if closed > opened or opened > expected:
            return None
        if opened == closed:
            if opened != expected or seen != orders:
                return None
            end = _timestamp(f["created_at"])
            funding = client.get_funding_cost(symbol, start, end)
            if funding is None or not math.isfinite(funding):
                return None
            gross = (exit_total - entry_total) * value * (1 if entry_side == "buy" else -1)
            return dict(entry_price=entry_total / opened, exit_price=exit_total / closed,
                        contracts=expected, entry_timestamp=start, exit_timestamp=end,
                        holding_duration_seconds=end - start, exit_order_id=oid,
                        gross_pnl=gross, fees=fees, funding=funding,
                        net_pnl=round(gross - fees - funding, 8))
    return None


def bracket_fill(client, symbol, state):
    """Read-only fallback when entry history or accounting is incomplete."""
    ids = {str(state.get(key)): label for key, label in
           (("sl_order_id", "Stop loss"), ("tp_order_id", "Take profit"))
           if str(state.get(key)).isdigit()}
    if not ids or state.get("side") not in ("buy", "sell"):
        return None
    response = client.get_fills(symbol=symbol, page_size=100)
    if response.get("success") is not True:
        return None
    side = "sell" if state["side"] == "buy" else "buy"
    seen = set()
    matched = set()
    total = cost = 0
    for f in response["result"]:
        oid = str(f.get("order_id"))
        if oid not in ids:
            continue
        name = f.get("product_symbol") or (f.get("product") or {}).get("symbol")
        fid = str(f.get("id"))
        price, size = float(f["price"]), float(f["size"])
        if (name != symbol or f.get("side") != side or not f.get("id") or fid in seen
                or not math.isfinite(price * size) or min(price, size) <= 0):
            return None
        seen.add(fid)
        matched.add(oid)
        total += size
        cost += price * size
    if len(matched) == 1 and total == state["opened_contracts"] and math.isfinite(cost):
        return ids[matched.pop()], cost / total
