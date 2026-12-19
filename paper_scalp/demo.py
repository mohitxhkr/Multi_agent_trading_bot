"""Execution-venue checks and recovery for owner-approved demo scalps."""
import math
import re
import time

from datetime import datetime
from multiagent_team.deterministic_safety_controller import DeterministicSafetyController
from .worker import market, TICK


class Blocked(Exception):
    pass


class DemoSafety(DeterministicSafetyController):
    """Separate 1:2 test policy. The normal controller keeps the Render minimum."""
    def minimum_rr(self):
        return 2.0


def require(ok, reason):
    if not ok:
        raise Blocked(reason)


def demo(c):
    require(c.environment == "testnet_india" and
            c.base_url == "https://cdn-ind.testnet.deltaex.org", "India demo required")


def result(response):
    require(response.get("success") is True and response.get("result") is not None,
            "exchange unavailable")
    return response["result"]


def orders(c):
    res = c._request("GET", "/v2/orders", params={"states": "open,pending", "page_size": 100})
    rows = result(res)
    require(isinstance(rows, list) and len(rows) < 100, "incomplete order snapshot")
    return rows


def positions(c):
    rows = result(c.get_positions())
    require(isinstance(rows, list), "invalid position snapshot")
    return [p for p in rows if float(p["size"]) != 0]


def portfolio(o, symbol):
    """Reserve pending entries as exposure. Protective exits add no exposure."""
    c = o.client
    active = []
    pending = []
    book = orders(c)
    for rows, dest in ((positions(c), active), (book, pending)):
        for row in rows:
            if dest is pending and (row.get("reduce_only") is True or
                    (row.get("bracket_order") is True and row.get("stop_order_type")
                     in ("stop_loss_order","take_profit_order"))):
                continue
            name = row.get("product_symbol") or row.get("symbol") or (row.get("product") or {}).get("symbol")
            require(name and name != symbol, "same symbol or unknown exposure")
            size = float(row["size"])
            if dest is pending:
                require(row["side"] in ("buy","sell"), "unknown pending side")
                size = abs(size) * (1 if row["side"]=="buy" else -1)
            require(math.isfinite(size) and size != 0, "unknown exposure")
            risk = max(float(row.get("dollar_risk") or 0), o.risk_manager.max_dollar_risk_per_trade)
            dest.append(dict(symbol=name, size=size, side="buy" if size>0 else "sell",
                             dollar_risk=risk))
    require(len(active)+len(pending)<min(2,o.risk_manager.max_concurrent_positions),
            "portfolio full")
    return active, pending


def plan(o, symbol, setup, price):
    from .worker import distances
    c = o.client
    demo(c)
    product = c.get_product_info(symbol)
    require(symbol in TICK and product and product["symbol"] == symbol
            and int(product.get("lot_size", 1)) == 1, "invalid demo product")
    tick = float(product["tick_size"])
    risk = distances(symbol, setup, price)[0]
    rr = 2.0
    stop = c.round_to_tick(symbol, price + math.ceil(risk / tick) * tick)
    target = c.round_to_tick(symbol, price - rr * (stop-price))
    require(math.isclose(c.round_to_tick(symbol, price), price, abs_tol=1e-8) and 0 < target < price < stop
            and (price-target)/(stop-price) >= rr-1e-8, "invalid ticks")
    price = c.round_to_tick(symbol,price)
    return dict(symbol=symbol, side="sell", contracts=1, leverage=10,
                entry_price=price, stop_loss_price=stop, take_profit_price=target,
                contract_value=float(product["contract_value"]), atr_14=setup["atr"],
                strategy_name="SC29 range" if setup["sideways"] else "SC29 trend",
                planned_rr_ratio=round((price-target)/(stop-price), 4),
                client_order_id=f"sc29{symbol}{setup['signal']}")


def validate(o, trade, confirmed=False):
    c = o.client
    demo(c)
    symbol, entry = trade["symbol"], trade["entry_price"]
    require(not o.emergency_controller.is_halted()[0], "paused")
    active, pending = portfolio(o,symbol)
    wallet = result(c.get_wallet_balances())
    equity = max((float(b["balance"]) for b in wallet if b["asset_symbol"] in ("USD","USDT")), default=0)
    risk = (trade["stop_loss_price"] - entry + .002 * entry) * trade["contract_value"]
    require(math.isfinite(equity) and 0 < risk <= min(o.risk_manager.max_dollar_risk_per_trade,
            equity*o.risk_manager.max_risk_per_trade_pct), "risk budget")
    require(risk+sum(p["dollar_risk"] for p in active+pending)
            <= o.risk_gatekeeper.max_portfolio_open_risk_usd, "portfolio risk")
    quote, _ = market(symbol)
    book = result(c._request("GET", "/v2/l2orderbook/"+symbol, params={"depth":10},
                             authenticated=False))
    bid, ask = (float(book[k][0]["price"]) for k in ("buy","sell"))
    buys, sells = (sum(float(x["size"]) for x in book[k]) for k in ("buy","sell"))
    mark = float(result(c.get_ticker(symbol, use_execution_venue=True))["mark_price"])
    drift = min(.15, o.telegram_bot.max_price_drift_pct)
    require(0 < bid < ask and max(bid,quote["bid"]) < entry and min(buys,sells)>0
            and all(abs(x-entry)*100/entry <= drift for x in (bid,ask,mark,quote["bid"],quote["ask"])),
            "price drift or marketable")
    stamp = min(quote["asof"],book["last_updated_at"])/1e6
    spread = max(ask-bid,quote["ask"]-quote["bid"])*100/entry
    flow = {"order_book_imbalance":{"obi_ratio":(buys-sells)/(buys+sells)}}
    decision = o.risk_gatekeeper.evaluate_candidate(
        dict(trade, spread_pct=spread, order_flow_profile=flow), leverage=trade["leverage"],
        reserved_entries=pending)
    require(decision.get("gate_decision") == "APPROVED" and decision["contracts"] >= 1
            and decision["leverage"] == trade["leverage"], "risk gate")
    require(portfolio(o,symbol)==(active,pending) and abs(time.time()-stamp)<10, "stale or changed")
    safety = o.demo_safety.validate_and_issue_token(
        dict(trade), equity, active+pending, market_data=dict(spread_pct=spread,data_timestamp=stamp),
        telegram_approval={"approved":True} if confirmed else None)
    require(safety.get("passed") is True, "safety gate")
    return safety["token"]


def submit(o, trade, deadline):
    c = o.client
    demo(c)
    require(time.time()<deadline and not o.emergency_controller.is_halted()[0], "expired or paused")
    portfolio(o,trade["symbol"])
    lev = result(c.set_leverage(trade["symbol"],trade["leverage"]))
    require(float(lev["leverage"]) == trade["leverage"], "leverage not verified")
    token = validate(o, trade, confirmed=True)
    require(not o.emergency_controller.is_halted()[0], "paused")
    order = o.execution_agent.submit_demo_scalp(
        dict(trade,gate_decision="APPROVED",owner_confirmed=True), token,
        o.demo_safety,deadline)
    require(order.get("success") and order.get("result",{}).get("id"),
            "submission unverified, check Delta demo")
    o.risk_gatekeeper.register_execution(trade["symbol"])


def reconcile(o, only_symbol=None):
    """Recover from exchange state. Only manage the exact last entry fill."""
    c = o.client
    demo(c)
    active = orders(c)
    now = time.time()
    for row in active:
        cid = row.get("client_order_id") or ""
        match = re.fullmatch(r"sc29(BTCUSD|ETHUSD)([0-9]{10})",cid)
        if (match and only_symbol in (None,match[1]) and row["side"]=="sell"
                and row["product_id"]==c.get_product_id(match[1])):
            if now >= int(match[2])+300 or o.emergency_controller.is_halted()[0]:
                require(c.cancel_order(match[1],row["id"]).get("success"),"cancel unverified")
                return cid+" cancel requested"
            return cid+" resting"
    for pos in positions(c):
        symbol = pos.get("product_symbol") or pos.get("symbol") or (pos.get("product") or {}).get("symbol")
        if symbol not in TICK or only_symbol not in (None,symbol) or float(pos["size"]) != -1:
            continue
        fills = result(c.get_fills(symbol))
        require(fills, "fills unavailable")
        fill = max(fills,key=lambda x:(x["created_at"],int(x["id"])))
        if fill["side"]!="sell" or float(fill["size"])!=1:
            continue
        history = result(c.get_order_history(symbol, page_size=50))
        row = next((r for r in history if str(r["id"])==str(fill["order_id"])),None)
        require(row, "entry history unavailable")
        cid = row.get("client_order_id") or ""
        if not re.fullmatch("sc29"+symbol+r"[0-9]{10}",cid):
            continue
        pid = c.get_product_id(symbol)
        require(pid and row["product_id"]==pid and row["side"]=="sell"
                and float(row["size"])==1 and float(pos["entry_price"])==float(fill["price"]),
                "position changed")
        children = [r for r in active if r["product_id"]==pid and r["side"]=="buy"
                    and (r.get("reduce_only") or r.get("bracket_order"))]
        protected = all(any(r.get("stop_order_type")==kind and
                        float(r.get("stop_price") or 0)==float(row.get(field) or -1)
                        for r in children) for kind,field in (
                        ("stop_loss_order","bracket_stop_loss_price"),
                        ("take_profit_order","bracket_take_profit_price")))
        filled = datetime.fromisoformat(fill["created_at"].replace("Z","+00:00")).timestamp()
        if not protected or now >= (int(filled)//60+29)*60:
            require(any(
                p.get("product_id")==pid and float(p["size"])==-1 and p["entry_price"]==pos["entry_price"]
                for p in positions(c)), "position changed")
            response = c._request("POST","/v2/orders",single_attempt=True,payload=dict(
                product_id=pid,size=1,side="buy",order_type="market_order",
                reduce_only=True,client_order_id="x"+cid))
            result(response)
            return cid+(" timeout exit requested" if protected else "protection unverified, exit requested")
        if hasattr(o,"trailing_stop_manager"):
            o.trailing_stop_manager.demo_brackets[symbol] = (float(pos["entry_price"]),time.monotonic())
        return cid+" filled, protected"
    return "flat"
