"""
Telegram Notification Engine for Delta Exchange Multi-Agent Trading Bot.
Delivers real-time trade alerts, liquidity sweep notifications, execution receipts,
and portfolio health updates directly to your Telegram chat or channel.
"""

from typing import Dict, Any, Optional
import html
import os
import logging
from src.telegram_transport import telegram_request
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("telegram-notifier")


def _esc(value: Any, limit: int = 300) -> str:
    """HTML-escape dynamic values before inserting into Telegram HTML messages."""
    text = " ".join(str(value if value is not None else "").split())
    return html.escape(text[:limit])


def fmt_p(p: float) -> str:
    """Format price with magnitude-aware precision."""
    if p < 0.001:
        return f"${p:,.7f}"
    elif p < 0.1:
        return f"${p:,.6f}"
    elif p < 1.0:
        return f"${p:,.5f}"
    elif p < 10.0:
        return f"${p:,.4f}"
    else:
        return f"${p:,.2f}"


class TelegramNotifier:
    """
    Lightweight Telegram bot client using standard HTTP requests.
    Requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in environment or .env.
    """

    def __init__(
        self,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        enabled: bool = True
    ):
        self.bot_token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        self.chat_id = (chat_id or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        self.enabled = enabled and bool(self.bot_token and self.chat_id)
        self.base_url = f"https://api.telegram.org/bot{self.bot_token}" if self.bot_token else ""

        try:
            from src.telegram_subscriber_manager import TelegramSubscriberManager
            is_mock_token = (
                not self.bot_token
                or self.bot_token.startswith(("test", "TEST", "MOCK", "mock", "123:"))
                or ":" not in self.bot_token
            )
            if not is_mock_token:
                self.subscriber_manager = TelegramSubscriberManager()
                if self.chat_id:
                    self.subscriber_manager.register_subscriber(self.chat_id, {"first_name": "Admin"}, role="admin")
            else:
                self.subscriber_manager = None
        except Exception:
            self.subscriber_manager = None

        if not self.enabled:
            logger.info("TelegramNotifier: Disabled (TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured in environment).")

    def test_connection(self) -> Dict[str, Any]:
        """Test API connectivity with Telegram getMe endpoint."""
        if not self.bot_token:
            return {"success": False, "error": "TELEGRAM_BOT_TOKEN is not configured in .env"}

        try:
            url = f"{self.base_url}/getMe"
            data = telegram_request(url)
            if data.get("ok"):
                bot_info = data.get("result", {})
                return {
                    "success": True,
                    "bot_name": bot_info.get("first_name"),
                    "bot_username": f"@{bot_info.get('username')}",
                    "chat_id_configured": bool(self.chat_id)
                }
            return {"success": False, "error": data.get("description", "Unknown Telegram API error")}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def send_message(self, text: str, parse_mode: str = "HTML", chat_id: Optional[str] = None) -> bool:
        """Send formatted text message to the configured or specified Telegram chat."""
        target_chat = chat_id or self.chat_id
        if not self.bot_token or not target_chat or (not self.enabled and not chat_id):
            logger.debug(f"TelegramNotifier (Simulated): {text[:80]}...")
            return False

        try:
            url = f"{self.base_url}/sendMessage"
            payload = {
                "chat_id": target_chat,
                "text": text,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True
            }
            data = telegram_request(url, json=payload)
            if data.get("ok"):
                return True
            logger.warning(f"Telegram send failed: {data.get('description')}")
            return False
        except Exception as e:
            logger.error(f"Telegram network exception: {e}")
            return False

    def broadcast_message(
        self,
        text: str,
        parse_mode: str = "HTML",
        topic: Optional[str] = None
    ) -> int:
        """
        Broadcast formatted text message to primary admin and all active subscribers.
        Returns the number of successful deliveries.
        """
        if not self.bot_token:
            return 0

        target_ids = set()
        if self.chat_id:
            target_ids.add(str(self.chat_id))

        if self.subscriber_manager:
            for sub in self.subscriber_manager.get_active_subscribers(topic=topic):
                cid = str(sub.get("chat_id", "")).strip()
                if cid:
                    target_ids.add(cid)

        successful_sends = 0
        for cid in target_ids:
            try:
                url = f"{self.base_url}/sendMessage"
                payload = {
                    "chat_id": cid,
                    "text": text,
                    "parse_mode": parse_mode,
                    "disable_web_page_preview": True
                }
                data = telegram_request(url, json=payload)
                if data.get("ok"):
                    successful_sends += 1
                else:
                    err_desc = str(data.get("description", ""))
                    if "blocked" in err_desc.lower() or "chat not found" in err_desc.lower():
                        if self.subscriber_manager:
                            self.subscriber_manager.mark_subscriber_blocked(cid)
            except Exception as e:
                logger.warning(f"Telegram broadcast send to {cid} failed: {e}")

        logger.info(f"TelegramNotifier: Broadcast message delivered to {successful_sends}/{len(target_ids)} subscribers.")
        return successful_sends

    def broadcast_photo(
        self,
        photo_path_or_bytes: Any,
        caption: Optional[str] = None,
        parse_mode: str = "HTML",
        topic: Optional[str] = None
    ) -> int:
        """
        Broadcast chart photo to primary admin and all active subscribers.
        Returns the number of successful deliveries.
        """
        if not self.bot_token:
            return 0

        target_ids = set()
        if self.chat_id:
            target_ids.add(str(self.chat_id))

        if self.subscriber_manager:
            for sub in self.subscriber_manager.get_active_subscribers(topic=topic):
                cid = str(sub.get("chat_id", "")).strip()
                if cid:
                    target_ids.add(cid)

        img_bytes = None
        if isinstance(photo_path_or_bytes, (bytes, bytearray)):
            img_bytes = photo_path_or_bytes
        elif isinstance(photo_path_or_bytes, str) and os.path.exists(photo_path_or_bytes):
            try:
                with open(photo_path_or_bytes, "rb") as f:
                    img_bytes = f.read()
            except Exception as e:
                logger.error(f"Failed to read image for photo broadcast: {e}")
                return 0

        if not img_bytes:
            return 0

        successful_sends = 0
        for cid in target_ids:
            try:
                url = f"{self.base_url}/sendPhoto"
                data = {"chat_id": cid}
                if caption:
                    data["caption"] = caption[:1020]
                    data["parse_mode"] = parse_mode
                files = {"photo": ("candlestick_chart.png", img_bytes, "image/png")}
                data_res = telegram_request(url, data=data, files=files)
                if data_res.get("ok"):
                    successful_sends += 1
                else:
                    err_desc = str(data_res.get("description", ""))
                    if "blocked" in err_desc.lower() or "chat not found" in err_desc.lower():
                        if self.subscriber_manager:
                            self.subscriber_manager.mark_subscriber_blocked(cid)
            except Exception as e:
                logger.warning(f"Telegram broadcast photo to {cid} failed: {e}")

        logger.info(f"TelegramNotifier: Broadcast photo delivered to {successful_sends}/{len(target_ids)} subscribers.")
        return successful_sends

    def send_alert(self, text: str, parse_mode: str = "HTML") -> bool:
        """Send an urgent alert message to Telegram."""
        return self.send_message(text, parse_mode=parse_mode)

    def send_photo(
        self,
        photo_path_or_bytes: Any,
        caption: Optional[str] = None,
        parse_mode: str = "HTML",
        chat_id: Optional[str] = None
    ) -> bool:
        """
        Send candlestick chart photo to Telegram with optional HTML caption.
        Accepts file path (str) or binary buffer/bytes.
        """
        target_chat = chat_id or self.chat_id
        if not self.enabled and not chat_id:
            logger.debug("TelegramNotifier: Disabled. Skipping send_photo.")
            return False

        try:
            url = f"{self.base_url}/sendPhoto"
            data = {"chat_id": target_chat}
            if caption:
                # Telegram caption maximum length is 1024 characters
                data["caption"] = caption[:1020]
                data["parse_mode"] = parse_mode

            if isinstance(photo_path_or_bytes, (bytes, bytearray)):
                files = {"photo": ("candlestick_chart.png", photo_path_or_bytes, "image/png")}
                data_res = telegram_request(url, data=data, files=files)
            elif isinstance(photo_path_or_bytes, str) and os.path.exists(photo_path_or_bytes):
                with open(photo_path_or_bytes, "rb") as f:
                    files = {"photo": (os.path.basename(photo_path_or_bytes), f, "image/png")}
                    data_res = telegram_request(url, data=data, files=files)
            else:
                logger.error(f"TelegramNotifier: Invalid photo target '{photo_path_or_bytes}'")
                return False

            if data_res.get("ok"):
                return True
            logger.warning(f"Telegram sendPhoto failed: {data_res.get('description')}")
            return False
        except Exception as e:
            logger.error(f"Telegram sendPhoto network exception: {e}")
            return False

    def send_daily_morning_briefing(self, briefing_text: str) -> bool:
        """Send formatted Daily Morning Crypto News Briefing & Sentiment Card to Telegram."""
        return self.send_message(briefing_text, parse_mode="HTML")

    def notify_perfect_trade_opportunity(self, trade_spec: Dict[str, Any]) -> bool:
        """
        Send instant notification when a high-probability trade opportunity is identified.
        """
        symbol = _esc(trade_spec.get("symbol", "N/A"), 24)
        side = str(trade_spec.get("side", "")).upper()
        emoji_dir = "🟢 LONG" if side == "BUY" else "🔴 SHORT"
        entry = float(trade_spec.get("entry_price") or 0.0)
        sl = float(trade_spec.get("stop_loss_price") or 0.0)
        tp = float(trade_spec.get("take_profit_price") or 0.0)
        rr = float(trade_spec.get("reward_to_risk_ratio") or trade_spec.get("planned_rr_ratio") or 2.0)
        contracts = trade_spec.get("contracts", 1)
        leverage = trade_spec.get("leverage", 25)
        strategy = _esc(str(trade_spec.get("strategy") or trade_spec.get("strategy_name") or "Technical Setup").replace("_", " "), 80)
        margin = float(trade_spec.get("required_margin_usd") or 0.0)
        score = trade_spec.get("score")
        score_line = f"• <b>Quality Score:</b> <b>{_esc(score, 16)}/100</b>\n" if score is not None else ""
        sl_pct = (abs(entry - sl) / entry * 100.0) if (entry > 0 and sl > 0) else 0.0
        tp_pct = (abs(tp - entry) / entry * 100.0) if (entry > 0 and tp > 0) else 0.0
        sl_pct_str = f" ({sl_pct:.2f}%)" if sl_pct > 0 else ""
        tp_pct_str = f" ({tp_pct:.2f}%)" if tp_pct > 0 else ""
        thesis = _esc(trade_spec.get("thesis", "High probability edge verified."), 220)

        message = (
            f"🎯 <b>[NEW TRADE OPPORTUNITY DETECTED]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Asset:</b> <code>{symbol}</code> {emoji_dir}\n"
            f"{score_line}"
            f"• <b>Strategy:</b> <i>{strategy}</i>\n"
            f"• <b>Leverage:</b> <code>{_esc(leverage, 12)}x Isolated</code>\n"
            f"• <b>Contracts:</b> <code>{_esc(contracts, 12)}</code> (Margin: ~${margin:,.2f})\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📍 <b>Entry:</b> <code>{fmt_p(entry)}</code>\n"
            f"🛑 <b>Stop Loss:</b> <code>{fmt_p(sl)}</code>{sl_pct_str}\n"
            f"🎯 <b>Take Profit:</b> <code>{fmt_p(tp)}</code>{tp_pct_str}\n"
            f"⚖️ <b>Reward/Risk:</b> <b>1 : {rr:.2f}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"💡 <i>{thesis}</i>\n"
            f"⚡ <i>Awaiting confirmation / execution pipeline...</i>"
        )
        return self.send_message(message)

    def notify_trade_execution(
        self,
        exec_result: Dict[str, Any],
        trade_spec: Dict[str, Any],
        wallet: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send instant receipt when order is submitted and live on Delta Exchange."""
        symbol = _esc(trade_spec.get("symbol", "N/A"), 24)
        side = str(trade_spec.get("side", "")).upper()
        emoji_dir = "🟢 LONG" if side == "BUY" else "🔴 SHORT"
        contracts = trade_spec.get("contracts", 1)
        entry = float(exec_result.get("entry_price") or trade_spec.get("entry_price") or 0.0)
        sl = float(trade_spec.get("stop_loss_price") or 0.0)
        tp = float(trade_spec.get("take_profit_price") or 0.0)
        leverage = exec_result.get("leverage") or trade_spec.get("leverage") or 25
        margin = float(trade_spec.get("required_margin_usd") or 0.0)
        risk = float(trade_spec.get("dollar_risk_usd") or 0.0)
        rr = float(trade_spec.get("reward_to_risk_ratio") or trade_spec.get("planned_rr_ratio") or 2.0)
        strategy = trade_spec.get("strategy") or trade_spec.get("strategy_name") or ""
        strat_line = f"• <b>Setup:</b> <i>{_esc(str(strategy).replace('_', ' ').title(), 80)}</i>\n" if strategy else ""
        order_id = exec_result.get("order_id")
        sl_oid = exec_result.get("stop_loss_order_id")
        tp_oid = exec_result.get("take_profit_order_id")
        oid_parts = []
        if order_id:
            oid_parts.append(f"Order <code>#{_esc(order_id, 32)}</code>")
        if sl_oid:
            oid_parts.append(f"SL <code>#{_esc(sl_oid, 32)}</code>")
        if tp_oid:
            oid_parts.append(f"TP <code>#{_esc(tp_oid, 32)}</code>")
        oid_line = f"• <b>IDs:</b> {' | '.join(oid_parts)}\n" if oid_parts else ""
        sl_pct = (abs(entry - sl) / entry * 100.0) if (entry > 0 and sl > 0) else 0.0
        tp_pct = (abs(tp - entry) / entry * 100.0) if (entry > 0 and tp > 0) else 0.0
        sl_pct_str = f" ({sl_pct:.2f}%)" if sl_pct > 0 else ""
        tp_pct_str = f" ({tp_pct:.2f}%)" if tp_pct > 0 else ""
        footer = self._format_wallet_stats_footer(wallet, None)

        message = (
            f"🚀 <b>[ORDER PLACED ON DELTA]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Asset:</b> <code>{symbol}</code> {emoji_dir}\n"
            f"{strat_line}"
            f"{oid_line}"
            f"• <b>Size:</b> <code>{_esc(contracts, 12)} contracts</code> ({_esc(leverage, 12)}x Isolated | Margin: ~${margin:,.2f})\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📍 <b>Entry:</b> <code>{fmt_p(entry)}</code>\n"
            f"🛑 <b>Stop Loss:</b> <code>{fmt_p(sl)}</code>{sl_pct_str} (Risk: ${risk:,.2f})\n"
            f"🎯 <b>Take Profit:</b> <code>{fmt_p(tp)}</code>{tp_pct_str} (1:{rr:.2f} R:R)\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🛡️ <i>Orderbook bracket active. Trailing Stop Sentinel engaged.</i>{footer}"
        )
        return self.send_message(message)

    def notify_order_filled(
        self,
        symbol: str,
        side: str,
        fill_price: float,
        contracts: int,
        leverage: Optional[float],
        sl: float,
        tp: float,
        wallet: Optional[Dict[str, Any]] = None,
        leverage_source: str = "position"
    ) -> bool:
        """Send instant notification when a pending order is FILLED on the orderbook."""
        sym_e = _esc(symbol, 24)
        leverage_label = f"{leverage:g}x {_esc(leverage_source, 24)}" if leverage else "Leverage unavailable"
        emoji_dir = "🟢 LONG" if str(side).upper() == "BUY" else "🔴 SHORT"
        sl_pct = (abs(fill_price - sl) / fill_price * 100.0) if (fill_price > 0 and sl > 0) else 0.0
        tp_pct = (abs(tp - fill_price) / fill_price * 100.0) if (fill_price > 0 and tp > 0) else 0.0
        sl_pct_str = f" ({sl_pct:.2f}%)" if sl_pct > 0 else ""
        tp_pct_str = f" ({tp_pct:.2f}%)" if tp_pct > 0 else ""
        footer = self._format_wallet_stats_footer(wallet, None)
        message = (
            f"⚡ <b>[ORDER FILLED &amp; POSITION ACTIVE]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Asset:</b> <code>{sym_e}</code> {emoji_dir}\n"
            f"• <b>Fill Price:</b> <code>{fmt_p(fill_price)}</code>\n"
            f"• <b>Size:</b> <code>{_esc(contracts, 12)} contracts</code> ({leverage_label})\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🛑 <b>Stop Loss:</b> <code>{fmt_p(sl)}</code>{sl_pct_str}\n"
            f"🎯 <b>Take Profit:</b> <code>{fmt_p(tp)}</code>{tp_pct_str}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🛡️ <i>Trailing stop starts at +1.2R. Stop placement depends on volatility.</i>{footer}"
        )
        return self.send_message(message)

    @staticmethod
    def _format_wallet_stats_footer(wallet: Optional[Dict[str, Any]], stats: Optional[Dict[str, Any]]) -> str:
        parts = []
        if isinstance(wallet, dict):
            eq = wallet.get("equity") or wallet.get("total_equity") or wallet.get("balance")
            if eq is not None:
                try:
                    parts.append(f"Equity: <b>${float(eq):,.2f}</b>")
                except (ValueError, TypeError):
                    pass
        if isinstance(stats, dict) and stats:
            wr = stats.get("win_rate_pct")
            total = stats.get("total_trades")
            if wr is not None and total:
                try:
                    parts.append(f"WR: <b>{float(wr):.1f}%</b> ({int(total)} trades)")
                except (ValueError, TypeError):
                    pass
        return f"\n📌 {' · '.join(parts)}" if parts else ""

    def notify_take_profit_hit(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        contracts: int,
        realized_pnl: float,
        return_pct: float,
        r_multiple: float,
        wallet: Optional[Dict[str, Any]] = None,
        stats: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send celebratory alert when Take Profit target is achieved!"""
        sym_e = _esc(symbol, 24)
        emoji_dir = "🟢 LONG" if str(side).upper() == "BUY" else "🔴 SHORT"
        pnl_line = f"${realized_pnl:+,.2f} USD"
        if return_pct:
            pnl_line += f" ({return_pct:+.1f}%)"
        entry_line = f"• <b>Entry → Exit:</b> <code>{fmt_p(entry_price)}</code> → <code>{fmt_p(exit_price)}</code>\n" if entry_price > 0 else f"• <b>Exit Price:</b> <code>{fmt_p(exit_price)}</code>\n"
        qty_line = f"• <b>Size:</b> <code>{_esc(contracts, 12)} contracts</code>\n" if contracts else ""
        footer = self._format_wallet_stats_footer(wallet, stats)
        message = (
            f"🎉 <b>[TAKE PROFIT TARGET HIT!]</b> 🏆\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Asset:</b> <code>{sym_e}</code> {emoji_dir}\n"
            f"{qty_line}"
            f"{entry_line}"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 <b>Net Result:</b> <b>{pnl_line}</b>\n"
            f"⚖️ <b>Payout:</b> <b>{r_multiple:+.2f}R Reward</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚡ <i>Exit confirmed from exchange fills.</i>{footer}"
        )
        return self.send_message(message)

    def notify_stop_loss_hit(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        contracts: int,
        realized_pnl: float,
        return_pct: float,
        exit_stage: str,
        wallet: Optional[Dict[str, Any]] = None,
        stats: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send alert when Stop Loss is hit, detailing capital preservation."""
        sym_e = _esc(symbol, 24)
        emoji_dir = "🟢 LONG" if str(side).upper() == "BUY" else "🔴 SHORT"
        entry_line = f"• <b>Entry → Exit:</b> <code>{fmt_p(entry_price)}</code> → <code>{fmt_p(exit_price)}</code>\n" if entry_price > 0 else f"• <b>Exit Price:</b> <code>{fmt_p(exit_price)}</code>\n"
        qty_line = f"• <b>Size:</b> <code>{_esc(contracts, 12)} contracts</code>\n" if contracts else ""
        stage_line = f"• <b>Stage:</b> <i>{_esc(exit_stage, 48)}</i>\n" if exit_stage else ""
        pnl_badge = f"${realized_pnl:+,.2f} USD" + (f" ({return_pct:+.1f}%)" if return_pct else "")
        footer = self._format_wallet_stats_footer(wallet, stats)
        message = (
            f"🛑 <b>[STOP LOSS HIT — CAPITAL SAFE]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Asset:</b> <code>{sym_e}</code> {emoji_dir}\n"
            f"{qty_line}"
            f"{entry_line}"
            f"{stage_line}"
            f"• <b>Realized PnL:</b> 🔴 <b>{pnl_badge}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🛡️ <i>Stop confirmed from exchange fills.</i>{footer}"
        )
        return self.send_message(message)

    def notify_profit_trailing_exit(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        contracts: int,
        realized_pnl: float,
        return_pct: float = 0.0,
        r_multiple: float = 0.0,
        wallet: Optional[Dict[str, Any]] = None,
        stats: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send alert when position exits in locked profit from trailing stop."""
        sym_e = _esc(symbol, 24)
        emoji_dir = "🟢 LONG" if str(side).upper() == "BUY" else "🔴 SHORT"
        entry_line = f"• <b>Entry → Exit:</b> <code>{fmt_p(entry_price)}</code> → <code>{fmt_p(exit_price)}</code>\n" if entry_price > 0 else f"• <b>Exit Price:</b> <code>{fmt_p(exit_price)}</code>\n"
        qty_line = f"• <b>Size:</b> <code>{_esc(contracts, 12)} contracts</code>\n" if contracts else ""
        pnl_icon = "🟢" if realized_pnl >= 0 else "🟠"
        footer = self._format_wallet_stats_footer(wallet, stats)
        message = (
            f"💰 <b>[PROFIT SECURED — TRAILING EXIT]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Asset:</b> <code>{sym_e}</code> {emoji_dir}\n"
            f"{qty_line}"
            f"{entry_line}"
            f"• <b>Realized PnL:</b> {pnl_icon} <b>${realized_pnl:+,.2f} USD</b> ({return_pct:+.1f}% | {r_multiple:+.2f}R)\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🎉 <i>Exit confirmed from exchange fills.</i>{footer}"
        )
        return self.send_message(message)

    def notify_breakeven_exit(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        contracts: int,
        realized_pnl: float,
        wallet: Optional[Dict[str, Any]] = None,
        stats: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send alert when position exits at Breakeven (capital protected)."""
        sym_e = _esc(symbol, 24)
        emoji_dir = "🟢 LONG" if str(side).upper() == "BUY" else "🔴 SHORT"
        entry_line = f"• <b>Entry → Exit:</b> <code>{fmt_p(entry_price)}</code> → <code>{fmt_p(exit_price)}</code>\n" if entry_price > 0 else f"• <b>Exit Price:</b> <code>{fmt_p(exit_price)}</code>\n"
        qty_line = f"• <b>Size:</b> <code>{_esc(contracts, 12)} contracts</code>\n" if contracts else ""
        pnl_icon = "🟢" if realized_pnl >= 0 else "🟠"
        footer = self._format_wallet_stats_footer(wallet, stats)
        message = (
            f"🛡️ <b>[BREAKEVEN EXIT — NET RESULT]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Asset:</b> <code>{sym_e}</code> {emoji_dir}\n"
            f"{qty_line}"
            f"{entry_line}"
            f"• <b>Realized PnL:</b> {pnl_icon} <b>${realized_pnl:+,.2f} USD</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚡ <i>Exit confirmed from exchange fills.</i>{footer}"
        )
        return self.send_message(message)

    def notify_circuit_breaker(self, reason: str, drawdown_pct: float) -> bool:
        """Send urgent alert if circuit breaker halts trading."""
        message = (
            f"⚠️ <b>[CIRCUIT BREAKER ALERT — TRADING HALTED]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Drawdown:</b> <code>{drawdown_pct:.2f}%</code>\n"
            f"• <b>Reason:</b> <i>{_esc(reason, 220)}</i>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🛑 <i>New trades paused to protect capital. Use <code>/status</code> or <code>/resume</code>.</i>"
        )
        return self.send_message(message)

