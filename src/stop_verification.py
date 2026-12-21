"""Read-only evidence for stop alerts. Never submit or cancel an order here."""
from src.position_snapshot import positive


def stop_issue(row, symbol, pid, size, mark):
    if not row:
        return "missing stop"
    price = positive(row.get("stop_price"))
    if not price or not positive(mark):
        return "invalid stop or mark"
    if (mark-price)*size <= 0:
        return f"STOP CROSSED at mark ${mark:,.2f}, stop ${price:,.2f}, position still open"
    if (not row.get("id") or str(row.get("product_id")) != str(pid) or not pid
            or row.get("product_symbol", symbol) != symbol
            or row.get("stop_order_type") != "stop_loss_order"
            or row.get("side") != ("sell" if size > 0 else "buy")
            or not (row.get("reduce_only") is True or row.get("bracket_order") is True)):
        return "stop identity or closing direction unverified"
    remaining = row.get("unfilled_size")
    if positive(row.get("size") if remaining is None else remaining) != abs(size):
        return "stop quantity mismatch"
    if row.get("state") != "pending":
        return "stop no longer confirmed pending"
    if row.get("stop_trigger_method") != "mark_price":
        return "mark trigger unverified"
    if row.get("order_type") == "limit_order" or positive(row.get("limit_price")):
        return "stop-limit may remain unfilled"
    if row.get("order_type") != "market_order":
        return "stop-market type unverified"
    return None


def verify_edit(client, symbol, pid, size, entry, oid, requested):
    try:
        orders = client.get_open_orders(include_pending=True)
        positions = client.get_positions()
        if (orders.get("success") is not True or positions.get("success") is not True
                or (orders.get("meta") or {}).get("after") or len(orders["result"]) >= 100):
            return "incomplete exchange response"
        pos, = [p for p in positions["result"] if str(p.get("product_id")) == str(pid)]
        if (float(pos["size"]) != size or positive(pos.get("entry_price")) != entry
                or pos.get("product_symbol", symbol) != symbol):
            return "position changed"
        row, = [r for r in orders["result"] if str(r.get("id")) == str(oid)]
        issue = stop_issue(row, symbol, pid, size, positive(pos.get("mark_price")))
        if issue:
            return issue
        if positive(row.get("stop_price")) != requested:
            return "requested stop price absent"
    except Exception:
        return "position or stop unavailable"
