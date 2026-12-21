"""Execution-venue checks and recovery for owner-approved demo scalps."""
import logging
import math
import re
import time
from src.stop_verification import stop_issue, verify_edit
from src.trade_alert_cards import trailing_cards, target_card, exit_card

from datetime import datetime
from multiagent_team.deterministic_safety_controller import DeterministicSafetyController
from .worker import market, TICK
from src.trade_policy import ENTRY_LOCK, current_trend, trailing_levels, next_target


class Blocked(Exception):
    pass


class DemoSafety(DeterministicSafetyController):
    """India demo 1:2 policy. Other environments retain their configured minimum."""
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


def protective(row):
    return row.get("reduce_only") is True or (
        row.get("bracket_order") is True and row.get("stop_order_type")
        in ("stop_loss_order", "take_profit_order"))


def regular_reservations(o, symbol, *, allow_same=False):
    """Reserve outstanding demo entries before sizing and again at confirmation."""
    from src.config import DEMO_LEVERAGE, india_demo
    from src.trade_policy import PRODUCTS
    if not india_demo(o.client):
        return []
    pending = []
    for row in orders(o.client):
        if protective(row):
            continue
        name = row.get("product_symbol") or row.get("symbol") or (row.get("product") or {}).get("symbol")
        require(allow_same or name != symbol, "Entry already pending for this symbol")
        require(name in TICK and row.get("side") in ("buy", "sell"), "Unknown pending exposure")
        size = abs(float(row["size"]))
        price = float(row.get("limit_price") or 0)
        require(math.isfinite(size * price) and size > 0 and price > 0, "Unknown pending margin")
        pending.append(dict(symbol=name, side=row["side"], size=size if row["side"] == "buy" else -size,
                            margin=size * price * PRODUCTS[name][0] / DEMO_LEVERAGE,
                            dollar_risk=o.risk_manager.max_dollar_risk_per_trade))
    return pending


def portfolio(o, symbol, parent=None):
    """Reserve pending entries as exposure. Protective exits add no exposure."""
    c = o.client
    active = []
    pending = []
    book = orders(c)
    for rows, dest in ((positions(c), active), (book, pending)):
        for row in rows:
            if dest is pending and protective(row):
                continue
            name = row.get("product_symbol") or row.get("symbol") or (row.get("product") or {}).get("symbol")
            require(name and (name != symbol or (parent and dest is active)),
                    "same symbol or unknown exposure")
            size = float(row["size"])
            if dest is pending:
                require(row["side"] in ("buy","sell"), "unknown pending side")
                size = abs(size) * (1 if row["side"]=="buy" else -1)
            require(math.isfinite(size) and size != 0, "unknown exposure")
            risk = max(float(row.get("dollar_risk") or 0), o.risk_manager.max_dollar_risk_per_trade)
            dest.append(dict(symbol=name, size=size, side="buy" if size>0 else "sell",
                             dollar_risk=risk))
            if name == symbol:
                require(size == parent["sign"] and float(row["entry_price"]) == parent["price"], "parent changed")
                dest[-1].update(entry_price=parent["price"])
    if parent:
        require(any(p["symbol"]==symbol for p in active), "parent closed")
    require(len(active)+len(pending)<2, "portfolio full")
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
    sign = setup.get("sign", -1)
    require((setup["kind"],sign) in (("regime_short",-1),("regime_long",1)), "invalid signal")
    rr = 2.0
    stop = c.round_to_tick(symbol, price - sign * math.ceil(risk / tick) * tick)
    target = c.round_to_tick(symbol, price + sign * rr * abs(stop-price))
    require(math.isclose(c.round_to_tick(symbol, price), price, abs_tol=1e-8) and min(target,stop)>0 and sign*target > sign*price > sign*stop
            and (price-target)/(stop-price) >= rr-1e-8, "invalid ticks")
    price = c.round_to_tick(symbol,price)
    from src.config import DEMO_LEVERAGE
    return dict(symbol=symbol, side="buy" if sign==1 else "sell", contracts=1, leverage=DEMO_LEVERAGE,
                signal_end=setup["signal"],sideways=setup["sideways"],
                close_location=setup.get("close_location"),
                entry_price=price, stop_loss_price=stop, take_profit_price=target,
                contract_value=float(product["contract_value"]), atr_14=setup["atr"],
                strategy_name="SC29 range" if setup["sideways"] else "SC29 trend",
                planned_rr_ratio=round((price-target)/(stop-price), 4),
                client_order_id=f"sc29{symbol}{setup['signal']}")


def market_checks(o, trade):
    """Check the same book, venue, price, and costs for signals and orders."""
    c = o.client
    symbol, entry, parent = trade["symbol"], trade["entry_price"], trade.get("parent")
    sign = 1 if trade["side"] == "buy" else -1
    quote, _ = market(symbol)
    book = result(c._request("GET", "/v2/l2orderbook/"+symbol, params={"depth":10},
                             authenticated=False))
    bid, ask = (float(book[k][0]["price"]) for k in ("buy","sell"))
    buys, sells = (sum(float(x["size"]) for x in book[k]) for k in ("buy","sell"))
    mark = float(result(c.get_ticker(symbol, use_execution_venue=True))["mark_price"])
    drift = min(.15, o.telegram_bot.max_price_drift_pct)
    if parent:
        winning = (min(mark,bid,quote["bid"]) > max(parent["price"],trade["stop_loss_price"]) and ask<=entry
                   if sign==1 else max(mark,ask,quote["ask"]) < min(parent["price"],trade["stop_loss_price"]) and bid>=entry)
        require(winning and time.time()<parent["deadline"]-60, "add stale")
    passive = entry < ask if sign==1 else bid < entry
    trade["marketable_limit"] = not passive
    require(all(sign*trade["stop_loss_price"] < sign*p < sign*trade["take_profit_price"]
                for p in (bid, ask, mark, quote["bid"], quote["ask"])), "outside approved bracket")
    require(sign*(trade["take_profit_price"]-entry)+1e-9 >= 2*sign*(entry-trade["stop_loss_price"]),
            "limit below 2R")
    require(0 < bid < ask and min(buys,sells)>0
            and all(abs(x-entry)*100/entry <= drift for x in (bid,ask,mark,quote["bid"],quote["ask"])),
            "price drift")
    stamp = min(quote["asof"],book["last_updated_at"])/1e6
    spread = max(ask-bid,quote["ask"]-quote["bid"])*100/entry
    from multiagent_team.strategy_agent import get_asset_config
    require(spread<=get_asset_config(symbol)["max_spread_pct"], "SPREAD_VETO")
    from src.entry_quality import quality
    try:
        trade["entry_quality"] = quality(
            trade, trade["scalp_history"],
            getattr(getattr(o, "adaptive_learner", None), "verified_trades", ()),
            scalp=True, spread=spread, product=c.get_product_info(symbol))
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise Blocked("Invalid setup or costs") from exc
    require(trade["entry_quality"]["net_rr"] > 0, "COST_VETO")
    flow = {"order_book_imbalance":{"obi_ratio":(buys-sells)/(buys+sells)}}
    require(abs(time.time()-stamp)<10, "stale quote")
    require(sign*flow["order_book_imbalance"]["obi_ratio"] > -.50, "ORDER_FLOW_VETO")
    return spread, flow, mark, stamp


def validate(o, trade, confirmed=False):
    c = o.client
    demo(c)
    symbol, entry = trade["symbol"], trade["entry_price"]
    require(not o.emergency_controller.is_halted()[0], "paused")
    parent = trade.get("parent")
    active, pending = portfolio(o,symbol,parent)
    require(trade.get("scalp_history",{}).get("passed") is True
            and 0<=time.time()-trade.get("checked_at",0)<60, "agent approval missing or stale")
    require(current_trend(trade.get("trend_snapshot"), time.time()), "STALE_TREND")
    require(len(active)+len(pending)+int(not parent)<=trade["allowed_positions"],"posture limit")
    wallet = result(c.get_wallet_balances())
    equity = max((float(b["balance"]) for b in wallet if b["asset_symbol"] in ("USD","USDT")), default=0)
    sign = 1 if trade["side"]=="buy" else -1
    require(trade["side"] in ("buy","sell") and sign*trade["stop_loss_price"] < sign*entry < sign*trade["take_profit_price"], "invalid direction")
    require(not parent or sign==parent["sign"], "opposite add")
    risk = (sign*(entry-trade["stop_loss_price"]) + .002 * entry) * trade["contract_value"]
    if parent:
        risk += (max(0,sign*(parent["price"]-trade["stop_loss_price"])) + .002*parent["price"])*trade["contract_value"]
    multiplier = trade["risk_multiplier"]
    require(math.isfinite(multiplier) and math.isfinite(equity) and 0 < risk <= min(1,multiplier)*
            min(o.risk_manager.max_dollar_risk_per_trade, equity*o.risk_manager.max_risk_per_trade_pct),
            "risk budget")
    require(risk+sum(p["dollar_risk"] for p in active+pending if p["symbol"]!=symbol)
            <= o.risk_gatekeeper.max_portfolio_open_risk_usd, "portfolio risk")
    spread, flow, mark, stamp = market_checks(o, trade)
    gate = o.risk_gatekeeper
    if parent:
        # Only this separately approved, one-time add has its own cooldown namespace.
        # Keep shared portfolio limits, circuit breaker and fresh-entry cooldown intact.
        from copy import copy
        gate = copy(gate)
        gate.last_trade_time = {}
    decision = gate.evaluate_candidate(
        dict(trade, spread_pct=spread, order_flow_profile=flow,
             tracked_positions={p["symbol"]:dict(contracts=abs(p["size"]),dollar_risk_usd=p["dollar_risk"])
                                for p in active}), leverage=trade["leverage"],
        reserved_entries=pending)
    if decision.get("gate_decision") != "APPROVED":
        logging.getLogger("demo-workflow").info("SC29 %s risk veto: %s",symbol,decision.get("reason"))
        raise Blocked("risk gate")
    require(decision["contracts"] >= 1
            and decision["leverage"] == trade["leverage"], "risk gate")
    require(portfolio(o,symbol,parent)==(active,pending) and abs(time.time()-stamp)<10, "stale or changed")
    if parent:
        next(p for p in active if p["symbol"]==symbol)["mark_price"] = mark
        verify_parent(c,trade,confirmed)
        require(abs(time.time()-stamp)<10, "stale add")
    safety = o.demo_safety.validate_and_issue_token(
        dict(trade, estimated_liquidation_price=decision["estimated_liquidation_price"],
             risk_cost_rate=decision["risk_cost_rate"],risk_budget=decision["risk_budget"]),
        equity, active+pending, market_data=dict(spread_pct=spread,data_timestamp=stamp),
        telegram_approval={"approved":True} if confirmed else None)
    require(safety.get("passed") is True, "safety gate")
    return safety["token"]


def submit(o, trade, deadline):
    from .workflow import qualify
    c = o.client
    demo(c)
    require(time.time()<deadline and not o.emergency_controller.is_halted()[0], "expired or paused")
    qualify(o,trade)
    validate(o,trade)
    require(time.time()<deadline and not o.emergency_controller.is_halted()[0],"expired or paused")
    parent = trade.get("parent")
    portfolio(o,trade["symbol"],parent)
    if parent:
        pid = c.get_product_id(trade["symbol"])
        current = result(c._request("GET", f"/v2/products/{pid}/orders/leverage", authenticated=True))
        require(float(current.get("leverage") or 0)==trade["leverage"],"parent leverage mismatch")
        require(time.time()<deadline and not o.emergency_controller.is_halted()[0],"expired or paused")
        require(c.edit_order(order_id=parent["sl_id"],symbol=trade["symbol"],
                             stop_price=trade["stop_loss_price"]).get("success"), "stop edit failed")
    else:
        lev = result(c.set_leverage(trade["symbol"],trade["leverage"]))
        require(float(lev["leverage"]) == trade["leverage"], "leverage not verified")
    token = validate(o, trade, confirmed=True)
    require(not o.emergency_controller.is_halted()[0], "paused")
    require(current_trend(trade.get("trend_snapshot"), time.time()), "STALE_TREND")
    order = o.execution_agent.submit_demo_scalp(
        dict(trade,gate_decision="APPROVED",owner_confirmed=True), token,
        o.demo_safety,deadline)
    if order.get("status") == "UNFILLED":
        return "Limit unfilled. No contracts entered."
    require(order.get("success") and order.get("result",{}).get("id"),
            "submission unverified, check Delta demo")
    o.risk_gatekeeper.register_execution(trade["symbol"])
    if not parent:
        # Record intent only. Wait for proof of ownership and reconciled closing fills.
        vars(o).setdefault("_scalp_intents", {})[trade["symbol"]] = dict(
            cid=trade["client_order_id"], strategy=trade["strategy_name"],
            entry_order_ids=[str(order["result"]["id"])], opened_contracts=1,
            side=trade["side"], last_seen=time.time(),
            contract_value=trade["contract_value"], initial_sl=trade["stop_loss_price"],
            initial_tp=trade["take_profit_price"], rank=trade["entry_quality"]["rank"])
    if parent:
        return "add submitted, verifying combined protection"
    return "submitted, awaiting exchange verification"


def owned_position(c, pos, symbol, active):
    """Prove ownership using entry fills and exchange client IDs, including on restart."""
    sign = 1 if float(pos["size"])>0 else -1
    side, close_side = ("buy","sell") if sign==1 else ("sell","buy")
    qty = abs(float(pos["size"]))
    if qty not in (1,2):
        return None
    fills = sorted(result(c.get_fills(symbol)),key=lambda x:(x["created_at"],str(x["id"])),reverse=True)
    require(fills, "fills unavailable")
    history = result(c.get_order_history(symbol, page_size=50))
    pid = c.get_product_id(symbol)
    def match(fill):
        row = next((r for r in history if str(r["id"])==str(fill["order_id"])),None)
        require(row, "entry history unavailable")
        return row

    last = fills[0]
    if last["side"]!=side or float(last["size"])!=1:
        return None
    latest = match(last)
    tag = latest.get("client_order_id") or ""
    if not re.fullmatch("(sc29|ad29)"+symbol+r"[0-9]{10}", tag):
        return None
    add = tag.startswith("ad29")
    cid = "sc29"+tag[4:]
    require(pid and latest["product_id"]==pid and latest["side"]==side
            and float(latest["size"])==1, "entry changed")
    if add and qty==1:
        require(float(pos["entry_price"])==float(last["price"]), "position changed")
        return dict(cid=cid,sign=sign,side=side,qty=1,protected=False,deadline=0)
    require(qty==1+int(add) and len(fills)>=qty, "unexpected size")
    original = fills[int(add)]
    row = match(original)
    require(row["client_order_id"]==cid and original["side"]==side and float(original["size"])==1
            and row["product_id"]==pid and row["side"]==side and float(row["size"])==1,
            "parent mismatch")
    price = float(original["price"])
    require(math.isclose(float(pos["entry_price"]),(price+float(last["price"]))/2,abs_tol=1e-6),
            "position changed")
    children = [r for r in active if r["product_id"]==pid and r["side"]==close_side
                and (r.get("reduce_only") is True or r.get("bracket_order") is True)
                and float(r.get("size") or 0)>=qty]
    sl = next((r for r in children if r.get("stop_order_type")=="stop_loss_order"),{})
    tp = next((r for r in children if r.get("stop_order_type")=="take_profit_order"),{})
    stop = float(sl.get("stop_price") or 0)
    target = float(tp.get("stop_price") or 0)
    original_tp = float(row.get("bracket_take_profit_price") or -1)
    initial_stop = float(row.get("bracket_stop_loss_price") or 0)
    entry = float(pos["entry_price"])
    risk = sign*(price-initial_stop)
    valid_target = target == original_tp
    if risk > 0 and target>0 and sign*(target-original_tp)>0:
        rung = round(sign*(target-entry)/risk)
        valid_target = (rung >= 3 and c.round_to_tick(symbol,entry+sign*rung*risk)==target
                        and sign*(stop-entry)+1e-8 >= (.4 if rung==3 else rung-3)*risk)
    protected = min(stop,target,initial_stop,original_tp)>0 and sign*target > sign*stop >= sign*initial_stop and valid_target
    if add:
        add_floor = float(latest.get("limit_price") or last["price"])
        protected = protected and sign*(stop-add_floor) >= -abs(add_floor-original_tp)/2-1e-8
    filled = datetime.fromisoformat(original["created_at"].replace("Z","+00:00")).timestamp()
    return dict(cid=cid,sign=sign,side=side,price=price,qty=qty,protected=protected,stop=stop,target=target,
                entry_order_ids=[str(f["order_id"]) for f in fills[:int(qty)]],
                initial_stop=float(row.get("bracket_stop_loss_price") or 0),
                sl_id=sl.get("id"),tp_id=tp.get("id"),deadline=(int(filled)//60+29)*60,filled=filled,
                attempted=any(r.get("client_order_id")=="ad29"+cid[4:] for r in history))


def parent_info(c, symbol):
    pos = next((p for p in positions(c) if (p.get("product_symbol") or p.get("symbol"))==symbol),None)
    if not pos:
        return None
    info = owned_position(c,pos,symbol,orders(c))
    require(info and info["protected"] and info["qty"]==1 and info["sl_id"]
            and not info["attempted"] and time.time()<info["deadline"]-60, "not eligible to add")
    return info


def add_plan(c, trade, end):
    parent = parent_info(c,trade["symbol"])
    if not parent:
        return trade
    require(end>parent["filled"],"need new signal")
    s = trade["symbol"]
    book = result(c._request("GET","/v2/l2orderbook/"+s,params={"depth":10},authenticated=False))
    tick = float(c.get_product_info(s)["tick_size"])
    target = parent["target"]
    require(trade["side"]==parent["side"], "opposite add")
    sign = parent["sign"]
    # Round the marketable IOC limit toward the book while preserving exactly 2R.
    steps = math.floor(sign*(target-float(book["sell" if sign==1 else "buy"][0]["price"]))/(2*tick))
    entry = c.round_to_tick(s,target-sign*2*steps*tick)
    stop = c.round_to_tick(s,entry-sign*steps*tick)
    require(min(target,stop)>0 and sign*target>sign*entry>sign*parent["price"] and sign*entry>sign*stop>sign*parent["stop"], "not a winning add")
    return dict(trade,parent=parent,is_scale_in=True,client_order_id="ad29"+parent["cid"][4:],
                entry_price=entry,stop_loss_price=stop,take_profit_price=target)


def verify_parent(c,trade,edited):
    parent = trade["parent"]
    actual = parent_info(c,trade["symbol"])
    require(actual and all(actual[k]==parent[k] for k in ("cid","price","target","deadline","sl_id","side"))
            and actual["stop"]==(trade["stop_loss_price"] if edited else parent["stop"]),
            "protection changed")


def _trail_scalp(c, manager, symbol, pos, info):
    """Edit one verified child per poll, prioritizing the protective stop."""
    entry = float(pos["entry_price"])
    mark = float(pos.get("mark_price") or 0)
    if not math.isfinite(mark) or mark <= 0:
        from multiagent_team.data_validator import normalize_quote
        tick = result(c.get_ticker(symbol, use_execution_venue=True))
        quote = normalize_quote(tick, time.time()) if tick.get("timestamp") else None
        if not quote:
            return
        mark = quote["mark_price"]
    # Keep the original fill's risk unit through stop moves and a confirmed add.
    sign = info.get("sign",-1)
    close_side = "sell" if sign==1 else "buy"
    risk = sign*(info["price"]-info["initial_stop"])
    if not (info["sl_id"] and math.isfinite(risk) and risk > 0 and sign*info["target"] > sign*mark > sign*entry):
        return
    progress = sign*(mark-entry)/risk
    if progress < 1.2:
        return
    volatile = manager._is_market_highly_volatile({"symbol": symbol})
    stage, lock, _ = trailing_levels(progress, 0, entry, risk, volatile)
    stop = c.round_to_tick(symbol, entry+sign*lock*risk)
    tighten = sign*mark > sign*stop > sign*info["stop"]
    target = next_target(entry, risk, sign, mark, info["stop"], info["target"])
    if not tighten and (target is None or not info.get("tp_id")):
        return
    if not ENTRY_LOCK.acquire(blocking=False):
        return
    try:
        # A Telegram-approved add may have tightened this child since the snapshot.
        children = orders(c)
        child = next((r for r in children if r.get("id")==info["sl_id"]
                      and r.get("product_id")==c.get_product_id(symbol)), None)
        if (not child or child.get("side")!=close_side or child.get("stop_order_type")!="stop_loss_order"
                or not (child.get("reduce_only") is True or child.get("bracket_order") is True)
                or float(child.get("size") or 0) != info["qty"]
                or float(child.get("stop_price") or 0)!=info["stop"]
                or time.time() >= info["deadline"]):
            return
        if not tighten:
            tp = next((r for r in children if r.get("id")==info["tp_id"]
                       and r.get("product_id")==child["product_id"]), None)
            if (not tp or tp.get("side")!=close_side or tp.get("stop_order_type")!="take_profit_order"
                    or not (tp.get("reduce_only") is True or tp.get("bracket_order") is True)
                    or float(tp.get("size") or 0)!=info["qty"]
                    or float(tp.get("stop_price") or 0)!=info["target"]):
                return
            new_tp = c.round_to_tick(symbol, target)
            if new_tp <= 0 or sign*(new_tp-info["target"])<=0:
                return
            params = dict(order_id=info["tp_id"],symbol=symbol,stop_price=new_tp)
            if tp.get("order_type")=="limit_order":
                params["limit_price"] = new_tp
            require(c.edit_order(**params).get("success") is True, "scalp TP edit unconfirmed")
            return
        params = dict(order_id=info["sl_id"],symbol=symbol,stop_price=stop)
        if child.get("order_type") == "limit_order":
            params["limit_price"] = stop
        require(c.edit_order(**params).get("success") is True, "scalp stop edit unconfirmed")
        issue = verify_edit(c, symbol, child["product_id"], sign*info["qty"], entry, info["sl_id"], stop)
        require(not issue, issue or "stop unverified")
        vars(manager).setdefault("_confirmed_trails", {})[symbol] = (info.get("cid"), stop, mark, volatile, stage)
    finally:
        ENTRY_LOCK.release()


def _scalp_levels(manager, symbol, pos, info):
    key = (info["cid"], info["qty"], info["stop"], info["target"])
    seen = vars(manager).setdefault("_scalp_levels", {})
    previous = seen.get(symbol)
    if previous == key:
        return
    if previous and previous[:2] == key[:2]:
        if info["stop"] == previous[2]:
            text = public = target_card(symbol, info["side"], info["stop"], info["target"])
        else:
            edit = vars(manager).get("_confirmed_trails", {}).pop(symbol, None)
            mark, volatile, stage = edit[2:] if edit and edit[:2] == (info["cid"], info["stop"]) else (None, None, 0)
            risk = abs(info.get("price", 0)-info.get("initial_stop", 0))
            text, public = trailing_cards(symbol, info["side"], float(pos["entry_price"]),
                                          info["stop"], info["target"], risk, mark, volatile, stage)
        manager.owner_alert(manager.telegram.send_message, text)
        manager._send_levels(public if "read only" in public else public + "\n<i>Read only</i>")
    else:
        manager.notify_filled_levels(symbol, info["side"], float(pos["entry_price"]),
                                     info["stop"], info["target"], "Automatic trailing · progressive TP")
    seen[symbol] = key


class ActionUnverified(Blocked):
    """An exchange action may already have been sent. Never retry it as a read."""


def stop_covers(pos, symbol, active):
    """Check exchange stop coverage without assuming ownership of regular trades."""
    size = float(pos["size"])
    closing = "sell" if size > 0 else "buy"
    pid = pos.get("product_id") or (pos.get("product") or {}).get("id")
    covered = 0.0
    for row in active:
        if pid and row.get("product_id"):
            if str(row["product_id"]) != str(pid):
                continue
        elif (row.get("product_symbol") or row.get("symbol")) != symbol:
            continue
        kind = row.get("stop_order_type")
        if kind != "stop_loss_order" and (kind or "stop" not in str(row.get("order_type"))):
            continue
        if row.get("side") != closing or not protective(row):
            continue
        price = float(row.get("stop_price") or 0)
        qty = float(row.get("unfilled_size") if row.get("unfilled_size") is not None else row.get("size") or 0)
        if math.isfinite(price) and price > 0 and math.isfinite(qty) and qty > 0:
            covered += qty
    return covered >= abs(size)


def reconcile(o, only_symbol=None, *, on_unprotected=None):
    """Recover from exchange state. Only manage the exact last entry fill."""
    c = o.client
    demo(c)
    active = orders(c)
    now = time.time()
    resting = None
    for row in active:
        cid = row.get("client_order_id") or ""
        match = re.fullmatch(r"sc29(BTCUSD|ETHUSD)([0-9]{10})",cid)
        if (match and only_symbol in (None,match[1]) and row["side"] in ("buy","sell")
                and row["product_id"]==c.get_product_id(match[1])):
            if now >= int(match[2])+300 or o.emergency_controller.is_halted()[0]:
                try:
                    require(c.cancel_order(match[1],row["id"]).get("success"),"cancel unverified")
                except Exception as exc:
                    raise ActionUnverified("order cancellation unverified") from exc
                return cid+" cancel requested"
            resting = cid+" resting"
    for pos in positions(c):
        symbol = pos.get("product_symbol") or pos.get("symbol") or (pos.get("product") or {}).get("symbol")
        if symbol not in TICK or only_symbol not in (None,symbol):
            continue
        if on_unprotected and not stop_covers(pos, symbol, active):
            on_unprotected("No full-size protective stop found")
        mark = float(pos.get("mark_price") or 0)
        if resting or abs(float(pos["size"])) not in (1,2):
            continue
        info = owned_position(c,pos,symbol,active)
        if not info:
            continue
        cid = info["cid"]
        intent = getattr(o, "_scalp_intents", {}).get(symbol)
        if not intent and info.get("entry_order_ids"):
            from src.trade_policy import PRODUCTS
            intent = dict(cid=cid, recovered=True, contract_value=PRODUCTS[symbol][0])
            vars(o).setdefault("_scalp_intents", {})[symbol] = intent
        if intent and intent["cid"] == cid and info.get("entry_order_ids"):
            intent.update(entry_order_ids=info["entry_order_ids"], opened_contracts=int(info["qty"]),
                          side=info["side"], last_seen=now, sl_id=info.get("sl_id"), tp_id=info.get("tp_id"))
        pid = c.get_product_id(symbol)
        protected = info["protected"]
        if not protected or now >= info["deadline"]:
            if not protected and on_unprotected:
                on_unprotected("Scalp bracket protection failed verification")
            try:
                require(any(
                    p.get("product_id")==pid and float(p["size"])==info["sign"]*info["qty"] and p["entry_price"]==pos["entry_price"]
                    for p in positions(c)), "position changed")
                response = c._request("POST","/v2/orders",single_attempt=True,payload=dict(
                    product_id=pid,size=int(info["qty"]),side="sell" if info["sign"]==1 else "buy",order_type="market_order",
                    reduce_only=True,client_order_id="x"+cid))
                result(response)
            except Exception as exc:
                raise ActionUnverified("reduce-only exit unverified") from exc
            return cid+(" timeout exit requested" if protected else "protection unverified, exit requested")
        if not math.isfinite(mark) or mark <= 0:
            tick = result(c.get_ticker(symbol, use_execution_venue=True))
            from multiagent_team.data_validator import normalize_quote
            quote = normalize_quote(tick, time.time()) if tick.get("timestamp") else None
            require(quote and quote.get("mark_price"), "execution mark unavailable")
            mark = quote["mark_price"]
            pos = dict(pos, mark_price=mark)
        if mark > 0:
            child = next((r for r in active if r.get("id") == info.get("sl_id")), None)
            issue = stop_issue(child, symbol, pid, float(pos["size"]), mark)
            if issue:
                if on_unprotected:
                    on_unprotected(issue)
                return cid+" stop unverified"
        if hasattr(o,"trailing_stop_manager"):
            o.trailing_stop_manager.demo_brackets[symbol] = (
                float(pos["entry_price"]), time.monotonic(), info["sign"],
                info["sign"]*(info["price"]-info["initial_stop"]), info["qty"])
            manager = o.trailing_stop_manager
            try:
                _scalp_levels(manager, symbol, pos, info)
            except Exception:
                logging.getLogger("demo-workflow").warning("SC29 level alert failed", exc_info=True)
            try:
                _trail_scalp(c, manager, symbol, pos, info)
                vars(manager).setdefault("_scalp_warnings", set()).discard(cid)
            except Exception:
                logging.getLogger("demo-workflow").warning("SC29 trailing check failed", exc_info=True)
                failures = vars(manager).setdefault("_scalp_warnings", set())
                if cid not in failures:
                    failures.add(cid)
                    manager.owner_alert(manager.telegram.send_message,
                        f"⚠️ {symbol} SC29 trailing check failed. Verify the stop on Delta.")
                manager.demo_brackets.pop(symbol, None)
                return cid+" trailing stop unverified"
        return cid+(" scaled, protected" if info["qty"]==2 else " filled, protected")
    return resting or "flat"

def learn_closed_scalp(o, symbol):
    """Only use fully reconciled, observed positions for ranking, never sizing or vetoes."""
    from src.fill_reconciliation import reconcile_exit
    intents = getattr(o, "_scalp_intents", {})
    intent = intents.get(symbol)
    if not intent or not intent.get("entry_order_ids") or time.time()-intent["last_seen"] > 3600:
        return
    result = reconcile_exit(o.client, symbol, intent)
    if result is None:
        manager = getattr(o, "trailing_stop_manager", None)
        if manager and not intent.get("pending_exit_notified"):
            intent["pending_exit_notified"] = True
            manager.owner_alert(
                manager.telegram.send_message,
                f"⏳ <b>{symbol} SC29</b> closed on Delta demo. Waiting for verified fills/funding before reporting final net P&amp;L and learning."
            )
        return
    if intent.get("recovered"):
        # No strategy/rank metadata survived. Never invent an outcome for learning.
        manager = getattr(o, "trailing_stop_manager", None)
        if manager:
            label = "Closed"
            if result["exit_order_id"] == str(intent.get("tp_id")):
                label = "Take profit filled"
            elif result["exit_order_id"] == str(intent.get("sl_id")):
                label = "Stop loss filled"
            text = exit_card(symbol, intent["side"], label, result["exit_price"])
            manager.owner_alert(manager.telegram.send_message,
                                text + f"\nNet P&amp;L ${result['net_pnl']:+.4f}")
            manager._send_levels(text + "\n<i>Read only</i>")
        if intents.get(symbol) is intent:
            intents.pop(symbol, None)
        return
    # Entry and exit are actual fills, so do not deduct modeled slippage again.
    record = dict(result, trade_id=intent["cid"], symbol=symbol, side=intent["side"],
                  strategy=intent["strategy"], contract_value=intent["contract_value"],
                  initial_sl=intent["initial_sl"], initial_tp=intent["initial_tp"],
                  confluence_score=intent["rank"], exit_reason="SC29_CLOSED")
    if result["exit_order_id"] == str(intent.get("tp_id")):
        record["exit_reason"] = "TAKE_PROFIT"
    elif result["exit_order_id"] == str(intent.get("sl_id")):
        record["exit_reason"] = "STOP_LOSS"
    learned, reason, row = o.adaptive_learner.ingest_trade_record(record, update_patterns=False)
    if not learned and not reason.startswith("DUPLICATE_TRADE"):
        logging.getLogger("demo-workflow").warning("SC29 ingestion failed for %s: %s", symbol, reason)
        return
    if intents.get(symbol) is intent:
        intents.pop(symbol, None)
    manager = getattr(o, "trailing_stop_manager", None)
    if learned and manager:
        pnl = result["net_pnl"]
        label = "💰 Profit booked" if pnl > 0 else "🔻 Loss booked" if pnl < 0 else "⚖️ Flat"
        exit_label = record["exit_reason"].replace("_", " ")
        text = exit_card(symbol, intent["side"], exit_label, result["exit_price"],
                         f"{label} · Net P&amp;L <b>${pnl:+.4f}</b> · {row['net_r']:+.2f}R")
        manager.owner_alert(manager.telegram.send_message, text +
                            "\n🧠 Adaptive learning · Verified outcome recorded for ranking")
        manager._send_levels(exit_card(symbol, intent["side"], exit_label, result["exit_price"]) +
                             "\n<i>Read only</i>")
