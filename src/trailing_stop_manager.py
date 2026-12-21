"""
Trailing Stop Loss & Profit Preservation Engine for Delta Exchange.
Uses the shared trailing_levels policy for regular positions.
"""

from typing import Dict, Any, List, Optional
import os
import math
import sys
import json
import time
from src.trade_policy import next_target, reserved_cost, target_at_rr, trailing_levels
from src.stop_verification import stop_issue, verify_edit
from src.fill_reconciliation import bracket_fill, reconcile_exit
from src.position_snapshot import original_bracket, positive, position_leverage
import logging

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from src.delta_client import DeltaExchangeClient, verified_positions
from src.trade_alert_cards import card, exit_card, trailing_cards, target_card
from src.telegram_notifier import TelegramNotifier
from src.technical_analysis import round_price

logger = logging.getLogger("trailing-stop-manager")


class TrailingStopManager:
    def __init__(
        self,
        client: Optional[DeltaExchangeClient] = None,
        telegram: Optional[TelegramNotifier] = None,
        state_file: str = "state/trailing_stop_state.json",
        risk_manager=None, learner=None,
    ):
        self.client = client or DeltaExchangeClient()
        self.telegram = telegram or TelegramNotifier()
        self.state_file = state_file
        self.risk_manager = risk_manager
        self.learner = learner
        self.state: Dict[str, Any] = self._load_state()
        self.level_dispatch = None
        from collections import deque
        from threading import Lock
        self._alerts = deque(maxlen=100)
        self._monitor_lock = Lock()

    def owner_alert(self, send, *args, **kwargs):
        """Retry failed owner notifications independently of exchange actions."""
        if not self._deliver_owner(send, args, kwargs):
            self._alerts.append((send, args, kwargs, 2))

    @staticmethod
    def _deliver_owner(send, args, kwargs):
        try:
            if send(*args, **kwargs) is not False:
                return True
        except Exception:
            logger.warning("Owner alert raised an exception", exc_info=True)
        logger.warning("Owner notification delivery failed")
        return False

    def _retry_owner(self, count):
        for _ in range(min(count, 3)):
            send, args, kwargs, remaining = self._alerts.popleft()
            if not self._deliver_owner(send, args, kwargs) and remaining > 1:
                self._alerts.append((send, args, kwargs, remaining - 1))


    def _load_state(self) -> Dict[str, Any]:
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"Failed to load trailing stop state: {e}")
        return {}

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
            temp = str(self.state_file) + ".tmp"
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, indent=2)
            os.replace(temp, self.state_file)
        except Exception as e:
            logger.error(f"Failed to save trailing stop state: {e}")

    def register_initial_trade(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        initial_sl: float,
        initial_tp: float,
        contracts: int,
        sl_order_id: Optional[int] = None,
        tp_order_id: Optional[int] = None,
        is_high_volatility: bool = False,
        trade_id: Optional[str] = None,
        atr: Optional[float] = None,
        leverage: Optional[int] = None,
        required_margin_usd: float = 0.0,
        dollar_risk_usd: float = 0.0,
        entry_order_id=None,
        trade_context=None,
    ) -> None:
        """Register newly entered trade parameters for exact R-multiple trailing calculations."""
        risk = abs(entry_price - initial_sl)
        effective_atr = float(atr) if (atr and atr > 0) else (risk * 0.85)
        ctx = trade_context or {}
        self.state[symbol] = {
            "symbol": symbol,
            "opened_contracts": int(contracts),
            "entry_order_ids": [str(entry_order_id)] if entry_order_id else [],
            "contract_value": ctx.get("contract_value"),
            "pattern_key": ctx.get("pattern_key"),
            "strategy": ctx.get("strategy") or ctx.get("strategy_name"),
            "regime": ctx.get("regime"),
            "confluence": ctx.get("confluence") or {},
            "confluence_score": ctx.get("score"),
            "trade_id": trade_id or f"trade_{symbol}",
            "side": side.lower(),
            "entry_price": float(entry_price),
            "initial_sl": float(initial_sl),
            "current_sl": float(initial_sl),
            "initial_tp": float(initial_tp),
            "current_tp": float(initial_tp),
            "risk_per_unit": float(risk),
            "atr": float(effective_atr),
            "contracts": int(contracts),
            "leverage": int(leverage) if leverage and int(leverage) > 0 else 0,
            "required_margin_usd": float(required_margin_usd or 0.0),
            "dollar_risk_usd": float(ctx.get("initial_risk_usd") or dollar_risk_usd or 0.0),
            "risk_cost_rate": reserved_cost(ctx),
            "highest_r_reached": 0.0,
            "lowest_r_reached": 0.0,
            "stage": 0,
            "sl_order_id": sl_order_id,
            "tp_order_id": tp_order_id,
            "is_high_volatility": is_high_volatility,
            "created_at": time.time(),
        }
        self._save_state()
        vol_note = " [HIGH VOLATILITY BUFFER ENGAGED]" if is_high_volatility else ""
        logger.info(f"Registered trade for trailing stop: {symbol} | Entry: {entry_price} | SL: {initial_sl} | Risk: {risk:.2f}{vol_note}")

    def scale_in_trade(
        self,
        symbol: str,
        additional_contracts: int,
        scale_in_price: float,
        new_sl_order_id: Optional[Any] = None,
        new_tp_order_id: Optional[Any] = None,
        entry_order_id=None,
        additional_risk=0.0,
    ) -> Dict[str, Any]:
        """
        Scale into an active winning trade by adding contracts and updating
        weighted average entry price and order IDs in persistent state.
        """
        if symbol not in self.state:
            logger.warning(f"TrailingStopManager: Cannot scale into {symbol} - no active registered trade found.")
            return {"success": False, "error": f"No active registered trade for {symbol}"}

        pos = self.state[symbol]
        old_contracts = int(pos.get("contracts", 0))
        old_entry = float(pos.get("entry_price", scale_in_price))
        total_contracts = old_contracts + int(additional_contracts)

        # Calculate weighted average entry price
        if total_contracts > 0:
            avg_entry = ((old_contracts * old_entry) + (additional_contracts * scale_in_price)) / total_contracts
        else:
            avg_entry = scale_in_price

        pos["opened_contracts"] = pos.get("opened_contracts", old_contracts) + int(additional_contracts)
        if entry_order_id:
            pos.setdefault("entry_order_ids", []).append(str(entry_order_id))
        pos["dollar_risk_usd"] = float(pos.get("dollar_risk_usd") or 0) + float(additional_risk)
        pos["contracts"] = total_contracts
        pos["entry_price"] = round(avg_entry, 4)
        pos["scale_in_count"] = int(pos.get("scale_in_count", 0)) + 1
        pos["last_scale_in_price"] = float(scale_in_price)
        pos["last_scale_in_time"] = time.time()

        if new_sl_order_id:
            pos["sl_order_id"] = new_sl_order_id
        if new_tp_order_id:
            pos["tp_order_id"] = new_tp_order_id

        self._save_state()
        logger.info(
            f"TrailingStopManager: Successfully scaled into {symbol}! "
            f"Added {additional_contracts} contracts. New Total: {total_contracts} contracts @ avg entry ${avg_entry:.4f}"
        )
        return {
            "success": True,
            "symbol": symbol,
            "added_contracts": additional_contracts,
            "total_contracts": total_contracts,
            "avg_entry": round(avg_entry, 4)
        }

    def _is_market_highly_volatile(self, pos_state: Dict[str, Any]) -> bool:
        """
        Check if the market or position is in high volatility mode,
        either from initial trade registration or live market posture state.
        """
        try:
            from multiagent_team.exposure_coach import POSTURE_STATE_FILE
            if os.path.exists(POSTURE_STATE_FILE):
                with open(POSTURE_STATE_FILE, "r", encoding="utf-8") as f:
                    posture_data = json.load(f)
                    if 0 <= time.time() - float(posture_data.get("observed_at", 0)) < 900:
                        state = (posture_data.get("volatility_by_symbol") or {}).get(pos_state.get("symbol"))
                        if state in ("HIGH_VOLATILITY", "NORMAL", "NORMAL_VOLATILITY", "LOW_VOLATILITY"):
                            return state == "HIGH_VOLATILITY"
        except Exception:
            pass
        return bool(pos_state.get("is_high_volatility"))

    def get_wallet_metrics(self) -> Dict[str, Any]:
        """Fetch fresh wallet metrics from Delta Exchange."""
        try:
            wallet = self.client.get_wallet_balances()
            meta = wallet.get("meta", {}) if isinstance(wallet, dict) else {}
            net_equity = float(meta.get("net_equity", 0.0) or 0.0)
            avail_usd = 0.0
            avail_inr = 0.0
            total_usd = 0.0
            total_inr = 0.0

            if isinstance(wallet, dict) and wallet.get("result"):
                for a in wallet["result"]:
                    if a.get("asset_symbol") == "USD":
                        avail_usd = float(a.get("available_balance", "0") or 0.0)
                        avail_inr = float(a.get("available_balance_inr", "0") or 0.0)
                        total_usd = float(a.get("balance", "0") or 0.0)
                        total_inr = float(a.get("balance_inr", "0") or 0.0)
                        break

            if net_equity <= 0:
                net_equity = total_usd

            return {
                "net_equity_usd": round(net_equity, 2),
                "available_usd": round(avail_usd, 2),
                "available_inr": round(avail_inr, 2),
                "total_usd": round(total_usd, 2),
                "total_inr": round(total_inr, 2)
            }
        except Exception as e:
            logger.error(f"Error fetching wallet metrics: {e}")
            return {
                "net_equity_usd": 0.0,
                "available_usd": 0.0,
                "available_inr": 0.0,
                "total_usd": 0.0,
                "total_inr": 0.0
            }

    def _send_levels(self, text):
        if self.level_dispatch:
            self.level_dispatch.submit(self._deliver_levels, text)
        else:
            self._deliver_levels(text)

    def _deliver_levels(self, text):
        """Only opt-in readers. Omit wallet information, quantities and controls."""
        try:
            manager = getattr(self.telegram, "subscriber_manager", None)
            if not manager:
                return
            seen = {"", str(self.telegram.chat_id).strip()}
            for sub in manager.get_active_subscribers(topic="levels"):
                chat = str(sub.get("chat_id") or "").strip()
                if chat not in seen:
                    seen.add(chat)
                    try:
                        if self.telegram.send_message(text, chat_id=chat) is False:
                            logger.warning("Telegram declined a subscriber level update")
                    except Exception:
                        logger.warning("Subscriber stop update failed", exc_info=True)
        except Exception:
            logger.warning("Subscriber list unavailable", exc_info=True)

    def notify_filled_levels(self, symbol, side, entry, stop, target, mode):
        if symbol not in ("BTCUSD", "ETHUSD") or not all(math.isfinite(x) and x > 0 for x in (entry, stop)):
            return
        levels = [f"• <b>Fill Price:</b> <code>${entry:,.2f}</code>",
                  f"🛑 <b>Stop Loss:</b> <code>${stop:,.2f}</code>"]
        if target and math.isfinite(target) and target > 0:
            levels.append(f"🎯 <b>Take Profit:</b> <code>${target:,.2f}</code>")
        text = card("⚡ <b>[ORDER FILLED &amp; POSITION ACTIVE]</b>", symbol, side, *levels)
        self._send_levels(text + f"\n🛡️ Filled · {mode}\n<i>Execution venue · read only</i>")

    def _advance_target(self, symbol, state, side, size, entry, risk, mark, sl, tp, allow_edit):
        """Use only confirmed, position-closing children of tracked regular entries."""
        if (symbol not in ("BTCUSD", "ETHUSD") or not (state.get("entry_order_ids") or state.get("verified_regular_entry"))
                or state.get("side") != side or state.get("opened_contracts") != abs(size)
                or not sl or not tp or not sl.get("stop_price") or not tp.get("id")):
            return
        closing = "sell" if side=="buy" else "buy"
        for child in (sl, tp):
            if (child.get("side") != closing or float(child.get("size") or 0) != abs(size)
                    or not (child.get("reduce_only") is True or child.get("bracket_order") is True)):
                return
        if state.get("scale_in_count") and state.get("contracts") != abs(size):
            return
        stop = float(sl["stop_price"])
        target = float(tp.get("stop_price") or tp.get("limit_price") or 0)
        if not math.isfinite(target) or target <= 0:
            return
        if state.get("current_tp") != target:
            if target != state.get("requested_tp"):
                return
            state.pop("requested_tp", None)
            state["current_tp"] = target
            text = target_card(symbol, side, stop, target)
            self.owner_alert(self.telegram.send_message, text)
            self._send_levels(text + "\n<i>Execution venue · read only</i>")
        if not allow_edit:
            return
        sign = 1 if side=="buy" else -1
        price = next_target(entry, risk, sign, mark, stop, target)
        if price is None:
            return
        price = self.client.round_to_tick(symbol, price)
        if price <= 0 or sign*(price-target) <= 0:
            return
        params = dict(symbol=symbol,order_id=int(tp["id"]))
        if tp.get("stop_price"):
            params["stop_price"] = price
        if tp.get("order_type")=="limit_order" or not tp.get("stop_price"):
            params["limit_price"] = price
        state["requested_tp"] = price
        if self.client.edit_order(**params).get("success") is not True:
            raise ValueError("TP edit unconfirmed")

    def check_and_update_trailing_stops(self) -> List[Dict[str, Any]]:
        """
        Inspect all open positions on Delta Exchange and trail Stop Losses if milestones reached.
        Detects order fills, Take Profit hits, and Stop Loss exits automatically.
        """
        if not self._monitor_lock.acquire(blocking=False):
            return []
        retry_count = len(self._alerts)
        try:
            return self._monitor_once()
        finally:
            try:
                self._retry_owner(retry_count)
            finally:
                self._monitor_lock.release()

    def _stop_warning(self, symbol, issue):
        warnings = vars(self).setdefault("_stop_warnings", {})
        if not issue:
            warnings.pop(symbol, None)
            return
        key = issue.split(" at mark")[0]
        old, when = warnings.get(symbol, (None, 0))
        if old != key or time.time()-when >= 300:
            warnings[symbol] = (key, time.time())
            self.owner_alert(self.telegram.send_message,
                f"\U0001f6a8 <b>{symbol} stop protection unverified</b>\n{issue}. Check Delta immediately.")

    def _monitor_once(self):
        positions_res = self.client.get_positions()
        active_positions = verified_positions(positions_res)
        if active_positions is None:
            return []

        active_symbols = {p.get("product_symbol") or p.get("symbol") for p in active_positions}

        # -----------------------------------------------------------------
        # STEP 1: DETECT CLOSED POSITIONS (Target Hit / Stop Loss Hit)
        # -----------------------------------------------------------------
        closed_symbols = [s for s in list(self.state.keys()) if s not in active_symbols]
        for sym in closed_symbols:
            pos_state = self.state[sym]
            try:
                settled = reconcile_exit(self.client, sym, pos_state)
            except Exception as exc:
                logger.warning("Could not reconcile %s (%s)", sym, type(exc).__name__)
                settled = None
            if not settled:
                if pos_state.get("risk_source") and not pos_state.get("exit_alerted"):
                    try:
                        hit = bracket_fill(self.client, sym, pos_state)
                    except Exception as exc:
                        logger.warning("Exit evidence unavailable for %s (%s)", sym, type(exc).__name__)
                        hit = None
                    if hit:
                        label, price = hit
                        text = exit_card(sym, pos_state["side"], label+" filled", price) + "\n<i>Read only</i>"
                        self.owner_alert(self.telegram.send_message, text + " · Net P&amp;L unavailable")
                        self._send_levels(text)
                        pos_state.update(exit_alerted=True, pending_exit=True)
                        if not pos_state.get("entry_order_ids"):
                            self.state.pop(sym, None)
                        self._save_state()
                        continue
                if not pos_state.get("pending_exit"):
                    pos_state["pending_exit"] = True
                    if pos_state.get("fill_notified") or pos_state.get("entry_order_ids") or pos_state.get("sl_order_id") or pos_state.get("tp_order_id"):
                        self.owner_alert(
                            self.telegram.send_message,
                            f"⏳ <b>{sym}</b> closed on exchange (no longer in open positions). "
                            "Waiting for verified fills/funding before reporting final net P&amp;L and learning."
                        )
                    logger.warning("Pending exit for %s. Awaiting matching fills and costs.", sym)
                    self._save_state()
                continue

            pos_state.update(settled)
            entry_p, exit_price = settled["entry_price"], settled["exit_price"]
            contracts = settled["contracts"]
            contract_value = pos_state["contract_value"]
            side, pnl = pos_state["side"], settled["net_pnl"]
            is_tp = str(pos_state.get("tp_order_id")) == settled["exit_order_id"]
            is_stop = str(pos_state.get("sl_order_id")) == settled["exit_order_id"]
            margin_used = float(pos_state.get("required_margin_usd") or 0)
            return_pct = pnl / margin_used * 100 if margin_used > 0 else 0.0
            risk = pos_state.get("dollar_risk_usd") or pos_state["risk_per_unit"] * contracts * contract_value
            r_achieved = round(pnl / risk, 2) if risk > 0 else 0
            mfe_r = max(pos_state.get("highest_r_reached", 0), r_achieved)
            mae_r = min(pos_state.get("lowest_r_reached", 0), r_achieved)
            pos_state.update(mfe_r=mfe_r, mae_r=mae_r)

            is_profit_trailing = is_stop and pnl > 0.01
            is_be = is_stop and abs(pnl) <= 0.01

            # Record in persistent trade journal with MFE/MAE
            from src.journal import record_trade_exit, get_performance_summary
            exit_reason = "EXCHANGE_CLOSE"
            if is_tp:
                exit_reason = "TAKE_PROFIT"
            elif is_stop:
                exit_reason = "PROFIT_TRAILING" if is_profit_trailing else "BREAKEVEN" if is_be else "STOP_LOSS"
            trade_id = pos_state.get("trade_id") or f"trade_{sym}"
            if self.risk_manager is not None:
                self.risk_manager.record_trade_outcome(pnl, trade_id=trade_id)
            record_trade_exit(
                trade_id=trade_id,
                exit_price=exit_price,
                realized_pnl_usd=pnl,
                exit_reason=exit_reason,
                postmortem_notes=f"Exited at stage {pos_state.get('stage', 0)} ({r_achieved:+.2f}R | Return: {return_pct:+.1f}% | MFE: +{mfe_r}R | MAE: {mae_r}R)",
                mfe_r=mfe_r,
                mae_r=mae_r, settlement=settled
            )

            self.state.pop(sym, None)
            self._save_state()
            # Get fresh wallet metrics & updated stats
            wallet_metrics = self.get_wallet_metrics()
            stats = get_performance_summary().get("stats", {})

            # Dispatch rich Telegram notification!
            if is_tp:
                self.owner_alert(self.telegram.notify_take_profit_hit,
                    symbol=sym,
                    side=side,
                    entry_price=entry_p,
                    exit_price=exit_price,
                    contracts=contracts,
                    realized_pnl=pnl,
                    return_pct=return_pct,
                    r_multiple=r_achieved,
                    wallet=wallet_metrics,
                    stats=stats
                )
            elif is_profit_trailing:
                self.owner_alert(self.telegram.notify_profit_trailing_exit,
                    symbol=sym,
                    side=side,
                    entry_price=entry_p,
                    exit_price=exit_price,
                    contracts=contracts,
                    realized_pnl=pnl,
                    return_pct=return_pct,
                    r_multiple=r_achieved,
                    wallet=wallet_metrics,
                    stats=stats
                )
            elif is_be:
                self.owner_alert(self.telegram.notify_breakeven_exit,
                    symbol=sym,
                    side=side,
                    entry_price=entry_p,
                    exit_price=exit_price,
                    contracts=contracts,
                    realized_pnl=pnl,
                    wallet=wallet_metrics,
                    stats=stats
                )
            elif is_stop:
                stage_label = "Initial Protective Stop Loss" if pos_state.get("stage", 0) == 0 else f"Trailing Stop (Stage {pos_state.get('stage')})"
                self.owner_alert(self.telegram.notify_stop_loss_hit,
                    symbol=sym,
                    side=side,
                    entry_price=entry_p,
                    exit_price=exit_price,
                    contracts=contracts,
                    realized_pnl=pnl,
                    return_pct=return_pct,
                    exit_stage=stage_label,
                    wallet=wallet_metrics,
                    stats=stats
                )

            else:
                self.owner_alert(self.telegram.send_message, f"{sym} closed at {exit_price:.4f}. Net result ${pnl:+.2f}.")

            if not pos_state.get("exit_alerted"):
                self._send_levels(exit_card(sym, side, exit_reason.replace("_", " "), exit_price) + "\n<i>Read only</i>")
            logger.info(f"Position closed for {sym}: {exit_reason} @ ${exit_price} (PnL: ${pnl:.2f})")

            # ---------------------------------------------------------
            # Agent 6: Adaptive Learning, Pattern Diagnosis & Self-Audit
            # ---------------------------------------------------------
            try:
                from multiagent_team.adaptive_learning import AdaptiveLearningEngine
                learner = self.learner or AdaptiveLearningEngine()
                reflection_res = learner.reflect_and_learn(
                    symbol=sym,
                    side=side,
                    entry_price=entry_p,
                    exit_price=exit_price,
                    realized_pnl=pnl,
                    r_multiple=r_achieved,
                    exit_reason=exit_reason,
                    trade_spec=pos_state
                )
                reflection_msg = learner.format_telegram_reflection(reflection_res)
                self.owner_alert(self.telegram.send_message, reflection_msg)
                logger.info(f"Prepared post-trade reflection for {sym} to Telegram.")
            except Exception as e:
                logger.error(f"Error during adaptive learning reflection: {e}")

            # Only the known sibling bracket can belong to this closed trade.
            if pos_state.get("risk_source"):
                continue  # recovered references are evidence only, never cancel by inference
            for key in ("sl_order_id", "tp_order_id"):
                order = str(pos_state.get(key))
                if order.isdigit() and order != settled["exit_order_id"]:
                    try:
                        self.client.cancel_order(sym, int(order))
                    except Exception as exc:
                        logger.warning("Bracket cleanup failed for %s (%s)", sym, type(exc).__name__)

        if not active_positions:
            return []

        # Fetch open orders to match bracket SL/TP orders
        try:
            open_orders_res = self.client.get_open_orders(include_pending=True) or {}
        except Exception:
            open_orders_res = {}
        if not open_orders_res.get("success") or not isinstance(open_orders_res.get("result"), list):
            for p in active_positions:
                self._stop_warning(p.get("product_symbol") or p.get("symbol"), "orders unavailable")
            logger.warning("Order list unavailable. Skipping bracket changes.")
            return []
        open_orders = open_orders_res["result"]
        if (open_orders_res.get("meta") or {}).get("after") or len(open_orders) >= 100:
            for p in active_positions:
                self._stop_warning(p.get("product_symbol") or p.get("symbol"), "incomplete orders")
            logger.warning("Incomplete order snapshot. Skipping bracket changes.")
            return []

        updates_made = []

        for pos in active_positions:
            symbol = pos.get("product_symbol") or pos.get("symbol", "")
            pid = pos.get("product_id")
            size = int(pos.get("size", 0))
            side = "buy" if size > 0 else "sell"
            entry_price = float(pos.get("entry_price", 0.0))
            mark_price = float(pos.get("mark_price") or 0)
            if symbol and entry_price > 0 and (not math.isfinite(mark_price) or mark_price <= 0):
                try:
                    from multiagent_team.data_validator import normalize_quote
                    ticker = self.client.get_ticker(symbol, use_execution_venue=True)
                    data = ticker.get("result") if ticker.get("success") else None
                    quote = normalize_quote(data, time.time()) if data and data.get("timestamp") else None
                    if not quote:
                        logger.warning("No fresh execution mark for %s", symbol)
                        continue
                    mark_price = quote["mark_price"]
                except Exception:
                    logger.warning("Execution mark unavailable for %s", symbol)
                    continue

            if not symbol or not math.isfinite(entry_price) or entry_price <= 0 or mark_price <= 0:
                continue

            # Find matching SL and TP orders by product symbol or product ID
            sl_order = None
            tp_order = None
            closing_side = "sell" if side == "buy" else "buy"
            for ord in open_orders:
                ord_pid = ord.get("product_id")
                ord_sym = ord.get("product_symbol")
                matches_prod = (ord_sym and ord_sym == symbol) or (ord_pid and pid and int(ord_pid) == int(pid))
                if matches_prod:
                    s_type = str(ord.get("stop_order_type", "") or "").lower()
                    o_type = str(ord.get("order_type", "") or "").lower()
                    o_side = str(ord.get("side", "") or "").lower()
                    is_reduce = bool(ord.get("reduce_only"))
                    if o_side and o_side != closing_side:
                        continue
                    # A take-profit child can itself be a stop-market order.
                    # Prefer explicit bracket types over generic order types.
                    if s_type == "take_profit_order":
                        tp_order = ord
                    elif s_type == "stop_loss_order":
                        sl_order = ord
                    elif not s_type and o_side == closing_side:
                        if "stop" in o_type and sl_order is None:
                            sl_order = ord
                        elif o_type == "limit_order" and is_reduce and tp_order is None:
                            tp_order = ord

            if symbol in ("BTCUSD", "ETHUSD"):
                issue = stop_issue(sl_order, symbol, pid, size, mark_price)
                if issue:
                    self._stop_warning(symbol, issue)
                if sl_order and issue:
                    continue
            # Retrieve or initialize state
            # The demo monitor owns SC29 trailing only while it verifies both
            # exchange children. Resume normal protection if that heartbeat stops.
            fixed = getattr(self, "demo_brackets", {}).get(symbol)
            if (fixed and abs(size) in (1,2) and (fixed[2] if len(fixed)>2 else -1)*size>0 and entry_price == fixed[0]
                    and time.monotonic() - fixed[1] < 20 and sl_order and tp_order):
                continue
            pos_state = self.state.get(symbol)
            # Migrate the old restart fallback even if the state file survived.
            if (pos_state and not pos_state.get("entry_order_ids") and not pos_state.get("risk_source")
                    and not pos_state.get("opened_contracts")):
                pos_state = None
            if pos_state and pos_state.get("risk_source") and (
                    pos_state.get("side") != side or pos_state.get("entry_price") != entry_price):
                pos_state = None
            if not pos_state:
                sign = 1 if side == "buy" else -1
                venue_stop = positive((sl_order or {}).get("stop_price"))
                venue_tp = positive((tp_order or {}).get("stop_price") or (tp_order or {}).get("limit_price"))
                initial_sl_val = initial_tp_val = None
                source = "unverified"
                original = original_bracket(self.client, pos, symbol)
                if original:
                    initial_sl_val, initial_tp_val, oid, cid = original
                    source = "exchange entry"
                else:
                    # Do not reuse another trade's journal entry for this symbol.
                    try:
                        with open("state/trade_journal.json", encoding="utf-8") as jf:
                            for t in reversed(json.load(jf).get("trades", [])):
                                if (t.get("symbol") != symbol or t.get("status") != "OPEN"
                                        or t.get("side") != side or t.get("contracts") != abs(size)
                                        or positive(t.get("entry_price")) != entry_price):
                                    continue
                                stop = positive(t.get("stop_loss"))
                                target = positive(t.get("take_profit"))
                                if stop and target and sign*stop < sign*entry_price < sign*target and target == venue_tp:
                                    initial_sl_val, initial_tp_val = stop, target
                                    source = "matched journal"
                                    break
                    except FileNotFoundError:
                        pass
                    except (OSError, ValueError, TypeError, AttributeError):
                        logger.warning("Could not match journal for %s", symbol)
                if not initial_sl_val and venue_stop and sign*(entry_price-venue_stop) > 0:
                    # A tight loss-side stop is valid. A much farther target can
                    # indicate an already tightened volatility-buffer stop.
                    if not venue_tp or sign*(venue_tp-entry_price) <= 3*(sign*(entry_price-venue_stop)):
                        initial_sl_val = venue_stop
                        source = "exchange stop"
                if not initial_sl_val and venue_stop and venue_tp:
                    from src.position_snapshot import deployment_risk
                    saved = deployment_risk(self.client, symbol, size, entry_price, venue_tp, venue_stop)
                    if saved:
                        initial_sl_val = entry_price-sign*saved
                        source = "verified deployment snapshot"
                risk = abs(entry_price-initial_sl_val) if initial_sl_val else None
                current_sl_val = venue_stop or initial_sl_val or 0
                initial_tp_val = initial_tp_val or venue_tp or 0
                pos_state = {
                    "symbol": symbol,
                    "side": side,
                    "entry_price": entry_price,
                    "initial_sl": initial_sl_val,
                    "current_sl": current_sl_val,
                    "initial_tp": initial_tp_val,
                    "current_tp": venue_tp or initial_tp_val,
                    "risk_per_unit": risk or 0,
                    "risk_source": source,
                    "next_recovery": time.time()+60,
                    "opened_contracts": abs(size),
                    "contracts": abs(size),
                    "fill_notified": True,
                    "highest_r_reached": 0.0,
                    "lowest_r_reached": 0.0,
                    "stage": 0,
                    "sl_order_id": sl_order.get("id") if sl_order else None,
                    "tp_order_id": tp_order.get("id") if tp_order else None,
                    "created_at": time.time(),
                }
                if original and cid.startswith(f"cl_{symbol}_{side}_"):
                    pos_state["verified_regular_entry"] = oid
                self.state[symbol] = pos_state
                logger.info("Recovered %s trailing risk from %s: %s", symbol, source, risk)
            elif (pos_state.get("risk_source") in ("unverified", "exchange stop", "verified deployment snapshot")
                  and time.time() >= pos_state.get("next_recovery", 0)):
                pos_state["next_recovery"] = time.time()+60
                original = original_bracket(self.client, pos, symbol)
                if original:
                    stop, target, oid, cid = original
                    pos_state.update(initial_sl=stop, initial_tp=target, risk_source="exchange entry",
                                     risk_per_unit=abs(entry_price-stop))
                    if cid.startswith(f"cl_{symbol}_{side}_"):
                        pos_state["verified_regular_entry"] = oid
                    if pos_state.pop("risk_warning", False):
                        self.owner_alert(self.telegram.send_message,
                            f"🛡️ {symbol} original risk recovered from the entry bracket. Trailing resumed.")

            verified = pos_state.get("verified_regular_entry")
            if verified and not pos_state.get("entry_order_ids") and symbol in ("BTCUSD", "ETHUSD"):
                from src.trade_policy import PRODUCTS
                pos_state.update(entry_order_ids=[str(verified)], contract_value=PRODUCTS[symbol][0],
                                 levels_sent_size=abs(size), trade_id=f"recovered_{symbol}_{verified}")
            if sl_order:
                pos_state["sl_order_id"] = sl_order.get("id")
            elif size != 0:
                # Emergency protective Stop Loss placement if protection missing
                logger.warning(f"⚠️ TrailingStopManager: Position {symbol} has NO Stop Loss order! Placing emergency stop...")
                emer_sl = round(entry_price * 0.985, 2) if side == "buy" else round(entry_price * 1.015, 2)
                known = positive(pos_state.get("current_sl")) or positive(pos_state.get("initial_sl"))
                if known and (known < mark_price if side == "buy" else known > mark_price):
                    emer_sl = (max if side == "buy" else min)(emer_sl, known)
                if (mark_price-emer_sl)*size <= 0 or (known and (mark_price-known)*size <= 0):
                    self._stop_warning(symbol, "stop level crossed, emergency replacement unsafe")
                    continue
                try:
                    placed_sl = self.client.place_protective_stop(
                        symbol=symbol,
                        size=abs(size),
                        side=side,
                        stop_price=emer_sl
                    )
                    if placed_sl.get("success"):
                        emer_id = placed_sl.get("result", {}).get("id")
                        issue = verify_edit(self.client, symbol, pid, size, entry_price, emer_id, emer_sl)
                        if issue:
                            self._stop_warning(symbol, issue)
                            continue
                        pos_state["sl_order_id"] = emer_id
                        pos_state["current_sl"] = emer_sl
                        self.telegram.send_message(
                            f"🛡️ <b>[EMERGENCY SL PLACED]</b> Active position <b>{symbol}</b> was missing Stop Loss.\n"
                            f"• Placed emergency stop market order at <code>${emer_sl:,.2f}</code>."
                        )
                except Exception as e_sl:
                    logger.error(f"Failed to place emergency SL for {symbol}: {e_sl}")

            if tp_order:
                pos_state["tp_order_id"] = tp_order.get("id")
            elif size != 0:
                # Auto-repair missing Take Profit order if an initial/current target exists
                target_tp_val = float(pos_state.get("current_tp") or pos_state.get("initial_tp") or 0.0)
                if target_tp_val <= 0:
                    try:
                        risk_est = float(pos_state.get("risk_per_unit") or (entry_price * 0.008))
                        stop_est = entry_price - risk_est if side == "buy" else entry_price + risk_est
                        target_tp_val = round_price(target_at_rr(entry_price, stop_est, side), entry_price)
                    except (TypeError, ValueError, OverflowError):
                        logger.warning("Cannot reconstruct take profit for %s from invalid risk", symbol)
                if target_tp_val > 0 and ((side == "buy" and target_tp_val > mark_price) or (side == "sell" and target_tp_val < mark_price)):
                    try:
                        placed_tp = self.client.place_take_profit(
                            symbol=symbol,
                            size=abs(size),
                            side=side,
                            take_profit_price=target_tp_val
                        )
                        if placed_tp.get("success"):
                            tp_id = placed_tp.get("result", {}).get("id")
                            pos_state["tp_order_id"] = tp_id
                            pos_state["current_tp"] = target_tp_val
                            logger.info(f"🛡️ TrailingStopManager: Attached missing Take Profit for {symbol} @ ${target_tp_val:.4f} (Order #{tp_id})")
                    except Exception as e_tp:
                        logger.warning(f"Failed to attach missing TP for {symbol}: {e_tp}")

            if pos_state.get("entry_order_ids") and not pos_state.get("fill_notified"):
                pos_state["entry_price"] = entry_price
                pos_state["risk_per_unit"] = abs(entry_price - pos_state["initial_sl"])
                pos_state.pop("pending_exit", None)
            # Sync partial fills or size adjustments
            if pos_state.get("contracts") != abs(size):
                pos_state["contracts"] = abs(size)

            # Notify Telegram when order transitions to FILLED on orderbook
            if not pos_state.get("fill_notified"):
                wallet_metrics = self.get_wallet_metrics()
                resolved_lev, leverage_source = position_leverage(self.client, pos)
                pos_state["leverage"] = resolved_lev
                self.owner_alert(self.telegram.notify_order_filled,
                    symbol=symbol,
                    side=side,
                    fill_price=entry_price,
                    contracts=abs(size),
                    leverage=resolved_lev, leverage_source=leverage_source,
                    sl=pos_state.get("current_sl", 0.0),
                    tp=pos_state.get("current_tp", 0.0),
                    wallet=wallet_metrics
                )
                pos_state["fill_notified"] = True
                self._save_state()

            risk_per_unit = positive(pos_state.get("risk_per_unit"))
            if not risk_per_unit:
                if not pos_state.get("risk_warning"):
                    self.owner_alert(self.telegram.send_message,
                        f"⚠️ {symbol} original risk unavailable. Trailing paused. Check SL and TP on Delta.")
                    pos_state["risk_warning"] = True
                continue

            # Calculate current R-multiple
            if side == "buy":
                gain = mark_price - entry_price
            else:
                gain = entry_price - mark_price

            current_r = gain / risk_per_unit
            pos_state["last_trailing_check"] = time.time()
            if current_r > pos_state.get("highest_r_reached", 0.0):
                pos_state["highest_r_reached"] = round(current_r, 2)
            if "lowest_r_reached" not in pos_state:
                pos_state["lowest_r_reached"] = 0.0
            if current_r < pos_state.get("lowest_r_reached", 0.0):
                pos_state["lowest_r_reached"] = round(current_r, 2)

            current_sl = pos_state.get("current_sl", pos_state["initial_sl"])
            if sl_order and sl_order.get("stop_price"):
                try:
                    venue_sl = float(sl_order["stop_price"])
                except (TypeError, ValueError):
                    venue_sl = None
                if not venue_sl or not math.isfinite(venue_sl) or venue_sl <= 0:
                    logger.warning("Skipping trail for %s with invalid exchange stop", symbol)
                    continue
                current_sl = (max if side == "buy" else min)(positive(current_sl) or venue_sl, venue_sl)
                pos_state["current_sl"] = current_sl
            current_stage = pos_state.get("stage", 0)
            sl_order_id = pos_state.get("sl_order_id")
            new_sl = None
            stage_narrative = ""
            new_stage = current_stage

            is_volatile = self._is_market_highly_volatile(pos_state)

            # Wait for the venue's actual stop child, even if fill notification came earlier.
            if (pos_state.get("entry_order_ids") and sl_order and sl_order.get("stop_price")
                    and pos_state.get("side") == side
                    and abs(size) == pos_state.get("opened_contracts")
                    and pos_state.get("levels_sent_size") != abs(size)):
                try:
                    tp = float((tp_order or {}).get("stop_price") or (tp_order or {}).get("limit_price") or 0)
                    self.notify_filled_levels(symbol, side, entry_price, venue_sl, tp,
                                              "Volatile trailing" if is_volatile else "Normal trailing")
                    pos_state["levels_sent_size"] = abs(size)
                except Exception:
                    logger.warning("Fill levels unavailable", exc_info=True)

            stage, lock, _ = trailing_levels(current_r, current_stage, entry_price, risk_per_unit, is_volatile, reserved_cost(pos_state))
            if lock is not None:
                sign = 1 if side == "buy" else -1
                candidate = self.client.round_to_tick(symbol, entry_price + sign * lock * risk_per_unit)
                if sign * (candidate - current_sl) > 0 and sign * (mark_price - candidate) > 0:
                    new_sl, new_stage = candidate, stage
                    stage_narrative, subscriber_card = trailing_cards(
                        symbol, side, entry_price, new_sl, positive((tp_order or {}).get("stop_price")
                        or (tp_order or {}).get("limit_price")), risk_per_unit, mark_price,
                        is_volatile, stage, reserved_cost(pos_state))

            try:
                self._advance_target(symbol, pos_state, side, size, entry_price, risk_per_unit,
                                     mark_price, sl_order, tp_order, new_sl is None)
            except Exception:
                logger.warning("TP update unconfirmed for %s", symbol, exc_info=True)
                if pos_state.get("tp_warning_stage") != current_stage:
                    pos_state["tp_warning_stage"] = current_stage
                    self.owner_alert(self.telegram.send_message, f"⚠️ {symbol} TP update unconfirmed. Check Delta.")

            # Apply order modification on Delta Exchange if SL updated
            if new_sl and sl_order_id:
                try:
                    sl_oid_clean = str(sl_order_id).replace("bracket_sl_", "").strip()
                    if sl_oid_clean.isdigit():
                        logger.info(f"Modifying SL order {sl_oid_clean} on Delta Exchange to ${new_sl}...")
                        edit_res = self.client.edit_order(
                            order_id=int(sl_oid_clean), product_id=int(pid), stop_price=new_sl)
                    else:
                        edit_res = {"success": False, "error": f"Non-numeric SL order ID: {sl_order_id}"}
                except Exception as ee:
                    logger.warning(f"Error editing SL order: {ee}")
                    edit_res = {"success": False, "error": str(ee)}

                if edit_res.get("success") is True:
                    issue = verify_edit(self.client, symbol, pid, size, entry_price, sl_oid_clean, new_sl)
                    if issue:
                        self._stop_warning(symbol, issue)
                        continue
                    self._stop_warning(symbol, None)
                    pos_state.pop("trail_failure_alert", None)
                    pos_state["current_sl"] = new_sl
                    pos_state["stage"] = new_stage
                    logger.info(f"✅ SL updated successfully to ${new_sl} for {symbol}")

                    # Notify Admin + Broadcast SL Trailing Level to Subscribers (Volatility Buffer & Normal Market)
                    if stage_narrative:
                        try:
                            self.owner_alert(self.telegram.send_message, stage_narrative)
                        except Exception:
                            logger.warning("Owner trailing update failed", exc_info=True)
                        self._send_levels(subscriber_card)

                    updates_made.append({
                        "symbol": symbol,
                        "new_sl": new_sl,
                        "new_tp": None,
                        "stage": new_stage,
                        "r_multiple": current_r,
                    })
                else:
                    logger.warning(f"Failed to edit SL order on Delta: {edit_res.get('error')}")
                    if pos_state.get("trail_failure_alert") != new_stage:
                        pos_state["trail_failure_alert"] = new_stage
                        self.owner_alert(self.telegram.send_message,
                            f"⚠️ <b>{symbol} trailing SL update unconfirmed</b>\n"
                            f"Stage {new_stage} · Requested ${new_sl:,.2f}. Verify the stop on Delta.")

        self._save_state()
        return updates_made
