"""Validate Delta depth before using it for pricing or directional evidence."""
import math
import time


def read_depth(book, symbol):
    try:
        stamp = float(book["last_updated_at"]) / 1e6
        if book.get("symbol", symbol) != symbol or not -2 <= time.time() - stamp < 10:
            raise ValueError("Stale or mismatched order book")
        tops, totals = [], []
        for key, direction in (("buy", -1), ("sell", 1)):
            rows = book[key][:10]
            prices = [float(row["price"]) for row in rows]
            sizes = [float(row["size"]) for row in rows]
            if (not prices or not all(math.isfinite(x) and x > 0 for x in prices + sizes)
                    or any(direction*(b-a) <= 0 for a,b in zip(prices,prices[1:]))):
                raise ValueError("Invalid order book depth")
            tops.append(prices[0])
            totals.append(sum(sizes))
        bid, ask = tops
        buys, sells = totals
        if bid >= ask or not math.isfinite(buys+sells):
            raise ValueError("Invalid order book spread or size")
        return dict(bid=bid, ask=ask, asof=stamp*1e6, obi_ratio=(buys-sells)/(buys+sells))
    except (AttributeError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Malformed order book") from exc


def venue_depth(client, symbol, *, execution):
    base = client.base_url if execution else client.market_data_base_url
    response = client._request("GET", "/v2/l2orderbook/"+symbol, params={"depth":10},
                               authenticated=False, base_url_override=base)
    if not isinstance(response, dict) or response.get("success") is not True:
        raise ValueError("Order book unavailable")
    return read_depth(response.get("result"), symbol)
