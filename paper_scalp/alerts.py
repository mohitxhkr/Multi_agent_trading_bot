"""Bounded BTC/ETH demo proposals. Only the configured private Telegram owner can accept."""
from datetime import datetime
import logging
import os
import secrets
from src.trade_policy import ENTRY_LOCK as ENTRY
import threading
import time

from .worker import IST, TICK, candles, delayed_limit, signal, utc
from .demo import ActionUnverified, Blocked, DemoSafety, add_plan, demo, plan, reconcile, require, submit, validate
# SC29 workflow disabled — regular trades/scalps only.
qualify = None

LOG = logging.getLogger("demo-scalps")
STATUS = {"state":"starting", "continuous":True, "rr":2}
LOCK = threading.Lock()


def snapshot():
    with LOCK:
        return dict(STATUS)


def update(**changes):
    with LOCK:
        STATUS.update(changes)


def clock(at):
    return datetime.fromtimestamp(at,IST).strftime("%d %b %H:%M IST")


class Gate:
    def __init__(self, bot):
        self.bot = bot
        self.owner = str(bot.chat_id or "").strip()
        # A subscriber list is never an approval identity.
        if not self.owner:
            if os.getenv("TELEGRAM_CHAT_IDS", "").strip():
                raise Blocked("owner missing: rename TELEGRAM_CHAT_IDS to TELEGRAM_CHAT_ID")
            raise Blocked("owner missing: set TELEGRAM_CHAT_ID")
        require(self.owner.isascii() and self.owner.isdecimal() and self.owner[0] != "0",
                "TELEGRAM_CHAT_ID must be one positive private owner ID")
        require(bot.is_configured, "Telegram unavailable: check TELEGRAM_BOT_TOKEN")
        self.pending = {}
        self.lock = threading.Lock()

    def send(self, text, markup=None):
        return self.bot.send_message(text, reply_markup=markup, chat_id=self.owner)

    def callback(self, cb):
        message = cb.get("message") or {}
        parts = cb["data"].split(":")
        if (len(parts)!=3 or parts[0]!="sc29" or parts[1] not in ("yes","no")
                or str(cb["from"].get("id"))!=self.owner
                or str(message.get("chat",{}).get("id"))!=self.owner):
            return "Unauthorized"
        with self.lock:
            item = self.pending.get(parts[2])
            if (not item or item["done"].is_set() or time.time()>=item["expires"]
                    or message.get("message_id")!=item["id"]):
                return "Expired or handled"
            item["confirmed"] = parts[1]=="yes"
            item["done"].set()
            return "Checking demo safety" if item["confirmed"] else "Rejected"

    def request(self, trade, end):
        key = secrets.token_hex(12)
        expires = end+240
        parent = trade.get("parent")
        if parent:
            expires = min(expires, parent["deadline"]-60)
        require(expires > time.time(), "proposal expired")
        card = dict(trade, trade_id=trade["client_order_id"], is_scale_in=bool(parent),
                    scale_in_parent={"existing_size": 1} if parent else {},
                    approve_by=clock(expires), cancel_at=clock(end+300),
                    exit_at=clock(parent["deadline"]) if parent else None)
        text = self.bot.format_trade_proposal_card(card, timeout_seconds=int(expires-time.time()))
        buttons = [[{"text":"✅ Confirm add" if parent else "✅ Confirm & Execute","callback_data":"sc29:yes:"+key},
                    {"text":"❌ Reject Trade","callback_data":"sc29:no:"+key}]]
        mid = self.send(text, {"inline_keyboard":buttons})
        require(mid, "delivery failed")
        item = dict(id=mid, expires=expires, done=threading.Event(), confirmed=False)
        with self.lock:
            self.pending[key] = item
        try:
            self.bot.broadcast_signal(card, self.owner, expires)
        except Exception:
            LOG.exception("Subscriber delivery unavailable")
        item["done"].wait(max(0, expires-time.time()))
        with self.lock:
            self.pending.pop(key)
        ok = item["confirmed"] and time.time()<expires
        answer = "Confirmed. Rechecking safety." if ok else "Rejected or expired. No entry."
        self.bot.edit_message_text(mid, text+"\n"+answer, {"inline_keyboard":[]}, chat_id=self.owner)
        return ok


def candidate(o, symbol, end):
    setup = signal(symbol,end)
    if not isinstance(setup,dict):
        return None
    require((setup["kind"],setup["sign"]) in (("regime_short",-1),("regime_long",1)) and setup["signal"]==end,
            "invalid signal")
    d = candles(symbol,end,end+60)
    price = delayed_limit(symbol,setup,d["c"][0],d["v"][0])
    if price is None:
        return None
    from .demo import positions, orders, protective, market_checks
    trade = plan(o,symbol,setup,price)
    active = positions(o.client)
    if len(active) + sum(not protective(row) for row in orders(o.client)) >= 2:
        qualify(o,trade)
        market_checks(o,trade)
        atr = float(trade["atr_14"])
        require(atr > 0 and .4 <= round(abs(price-trade["stop_loss_price"])/atr, 2) <= 3, "ATR veto")
        require(time.time()<end+150, "stale signal")
        o.telegram_bot.portfolio_signal(trade)
        raise Blocked("portfolio full · read-only")
    trade = add_plan(o.client,trade,end)
    qualify(o,trade)
    validate(o,trade)
    return trade


def review(o, gate, trade, end, wake):
    symbol = trade["symbol"]
    status = "rejected or expired"
    try:
        if gate.request(trade,end):
            with ENTRY:
                require(time.time()<end+240, "expired")
                status = submit(o,trade,end+240)
    except Blocked as exc:
        status = str(exc)
    except Exception as exc:
        LOG.warning("Demo review failed (%s)",type(exc).__name__)
        status = "review error"
    finally:
        wake.set()
    update(**{symbol:status})
    gate.send(f"🧪 {trade['client_order_id']} · {status}. Fills appear in Delta demo history.")





READ_RETRY_DELAYS = (2, 4)
UNAVAILABLE_STATUS = "Exchange checks unavailable after 3 attempts. Verify orders and positions on Delta demo."
UNAVAILABLE_ALERT_COOLDOWN = 1800


def notify_owner(o, gate, message):
    # Telegram latency must never hold up an emergency reduce-only exit.
    def deliver():
        o.trailing_stop_manager.owner_alert(lambda: bool(gate.send(message)))
    try:
        threading.Thread(target=deliver, daemon=True, name="sc29-owner-alert").start()
    except RuntimeError:
        LOG.warning("Cannot start owner alert thread, using direct delivery")
        deliver()


def monitor(o, gate, wake, symbol):
    previous = None
    fast_until = 0
    failures = 0
    alarm = False
    last_unavailable_alert = 0.0

    def unprotected(reason):
        nonlocal alarm, unsafe
        unsafe = True
        if not alarm:
            notify_owner(o, gate, f"🚨 {symbol} · {reason}. Check Delta demo immediately.")
            alarm = True

    while True:
        unsafe = False
        try:
            status = reconcile(o, symbol, on_unprotected=unprotected)
        except ActionUnverified as exc:
            failures = 0
            status = f"🚨 {exc}. Check Delta demo immediately."
        except Exception as exc:
            failures += 1
            LOG.warning("Demo reconciliation %s failed (attempt %d, %s)",
                        symbol, failures, type(exc).__name__)
            if unsafe:
                o.trailing_stop_manager.demo_brackets.pop(symbol, None)
                update(**{"monitor_"+symbol: "stop protection unverified"})
            if failures <= len(READ_RETRY_DELAYS):
                # Leave the last verified heartbeat to expire naturally.
                if wake.wait(READ_RETRY_DELAYS[failures-1]):
                    wake.clear()
                    fast_until = time.time()+300
                continue
            status = UNAVAILABLE_STATUS
        else:
            failures = 0
            if unsafe and status == "flat":
                # Regular positions are monitored here but never managed as scalps.
                status = "stop protection unverified"
            if not unsafe and not status.endswith("cancel requested"):
                alarm = False
        if not status.endswith(", protected"):
            o.trailing_stop_manager.demo_brackets.pop(symbol,None)
        if status == "flat":
            try:
                from .demo import learn_closed_scalp
                learn_closed_scalp(o, symbol)
            except Exception:
                LOG.warning("SC29 learning unavailable for %s", symbol, exc_info=True)
        update(**{"monitor_"+symbol:status.partition(" ")[2] if status.startswith("sc29") else status})
        if status != previous:
            if status == UNAVAILABLE_STATUS:
                now_ts = time.time()
                if now_ts - last_unavailable_alert >= UNAVAILABLE_ALERT_COOLDOWN:
                    notify_owner(o, gate, "🧪 Demo monitor · "+symbol+" · "+status)
                    last_unavailable_alert = now_ts
            elif status == "flat" and previous == UNAVAILABLE_STATUS:
                pass
            elif status != "stop protection unverified" and (status!="flat" or previous):
                text = status if status != "flat" else "Checks complete. No active SC29 scalp."
                notify_owner(o, gate, "🧪 Demo monitor · "+symbol+" · "+text)
            previous = status
        if status == UNAVAILABLE_STATUS:
            wait_sec = 60 if failures >= 5 else 30
        else:
            wait_sec = 5 if status!="flat" or time.time()<fast_until else 60
        if wake.wait(wait_sec):
            wake.clear()
            fast_until = time.time()+300


def run(o, gate, wake):
    today = datetime.now(IST).date()
    proposals = errors = checked = 0
    update(state="active",workflow="SC29-v4")
    while True:
        end = (int(time.time())//300+1)*300
        time.sleep(max(0,end+63-time.time()))
        date = datetime.now(IST).date()
        if date!=today:
            gate.send(f"🧪 Demo scalp review · {today} IST\nSince midnight or restart, "
                      f"{proposals} proposals, {checked} symbol checks, {errors} errors. "
                      "Check Delta demo history for actual fills and P&amp;L.")
            today = date
            proposals = errors = checked = 0
        for symbol in TICK:
            try:
                require(end+62<=time.time()<end+120, "outside window")
                trade = candidate(o,symbol,end)
                status = "no setup"
                if trade:
                    expected = "filled, protected" if trade.get("parent") else "flat"
                    require(snapshot().get("monitor_"+symbol)==expected and time.time()<end+150,
                            "monitor busy or stale")
                    threading.Thread(target=review,args=(o,gate,trade,end,wake[symbol]),daemon=True).start()
                    status = "proposed"
                    proposals += 1
            except Blocked as exc:
                status = str(exc)
                LOG.info("SC29 %s skipped: %s",symbol,status)
            except Exception as exc:
                errors += 1
                status = "data error"
                LOG.warning("Demo scan failed (%s)",type(exc).__name__)
            checked += 1
            update(**{symbol:status},last_close=utc(end),proposals=proposals,checked=checked,failed=errors)



def start(o):
    try:
        demo(o.client)
        gate = Gate(o.telegram_bot)
    except Blocked as exc:
        update(state=str(exc))
        return
    o.trailing_stop_manager.demo_brackets = {}
    wake = {symbol:threading.Event() for symbol in TICK}
    for symbol in TICK:
        threading.Thread(target=monitor,args=(o,gate,wake[symbol],symbol),daemon=True).start()
    if os.getenv("PAPER_SCALP_ALERTS","true").strip().lower() not in ("1","true","yes"):
        update(state="disabled")
        return
    o.demo_safety = DemoSafety(risk_manager=o.risk_manager, state_manager=o.state_manager)
    o.telegram_bot.demo_scalp_callback = gate.callback
    threading.Thread(target=run,args=(o,gate,wake),name="demo-scalps",daemon=True).start()
