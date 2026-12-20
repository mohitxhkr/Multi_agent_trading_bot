"""Bounded BTC/ETH demo proposals. Only the configured private Telegram owner can accept."""
from datetime import datetime
import logging
import os
import secrets
from src.trade_policy import ENTRY_LOCK as ENTRY
import threading
import time

from .worker import IST, TICK, candles, delayed_limit, signal, utc
from .demo import Blocked, DemoSafety, add_plan, demo, plan, reconcile, require, submit, validate
from .workflow import qualify

LOG = logging.getLogger("demo-scalps")
END = int(datetime(2027,1,19,4,0,tzinfo=IST).timestamp())
STATUS = {"state":"starting", "end_utc":utc(END), "rr":2}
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
        require(bot.is_configured and self.owner.isdecimal() and int(self.owner)>0,
                "private chat required")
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
    require(setup["kind"]=="regime_short" and setup["sign"]==-1 and setup["signal"]==end,
            "invalid signal")
    d = candles(symbol,end,end+60)
    price = delayed_limit(symbol,setup,d["c"][0],d["v"][0])
    if price is None:
        return None
    trade = add_plan(o.client,plan(o,symbol,setup,price),end)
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





def monitor(o, gate, wake, symbol):
    previous = None
    fast_until = 0
    while True:
        try:
            status = reconcile(o,symbol)
        except Exception as exc:
            LOG.warning("Demo reconciliation failed (%s)",type(exc).__name__)
            status = "reconciliation unavailable, check Delta demo immediately"
        if not status.endswith(", protected"):
            o.trailing_stop_manager.demo_brackets.pop(symbol,None)
        if status == "flat":
            try:
                from .demo import learn_closed_scalp
                learn_closed_scalp(o, symbol)
            except Exception:
                LOG.warning("SC29 learning unavailable for %s", symbol, exc_info=True)
        if status != previous:
            update(**{"monitor_"+symbol:status.partition(" ")[2] if status.startswith("sc29") else status})
            if status!="flat" or previous:
                gate.send("🧪 Demo monitor · "+symbol+" · "+status)
            previous = status
        if status=="flat" and time.time()>END+3600:
            return
        if wake.wait(5 if status!="flat" or time.time()<fast_until else 60):
            wake.clear()
            fast_until = time.time()+300


def run(o, gate, wake):
    today = datetime.now(IST).date()
    proposals = errors = checked = 0
    update(state="active",workflow="SC29-v3")
    while time.time()<END:
        end = (int(time.time())//300+1)*300
        time.sleep(max(0,min(END,end+63)-time.time()))
        if time.time()>=END:
            break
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
    update(state="finished")
    gate.send("🧪 Demo scalp test finished. Export SC29 demo orders, fills and transaction history for review.")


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
    if time.time()>=END:
        update(state="finished")
        return
    if os.getenv("PAPER_SCALP_ALERTS","true").strip().lower() not in ("1","true","yes"):
        update(state="disabled")
        return
    o.demo_safety = DemoSafety(risk_manager=o.risk_manager, state_manager=o.state_manager)
    o.telegram_bot.demo_scalp_callback = gate.callback
    threading.Thread(target=run,args=(o,gate,wake),name="demo-scalps",daemon=True).start()
