#!/usr/bin/env python3
"""
Cloud Entrypoint with Healthcheck Server & 24/7 Background Scanner.
Designed for Free-Tier Cloud Deployments (Render, Koyeb, Railway, VPS).
Provides an HTTP /health endpoint so free services stay awake 24/7.
"""

import sys
import os
import gc
import time
import threading
import logging
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import json

# Ensure UTF-8 output
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Lazy-loaded at runtime so HTTP /health binds $PORT immediately; kept at module scope for mockability
DeltaExchangeClient = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("cloud-runner")

# Global health status
scanner_status = {
    "status": "INITIALIZING",
    "uptime_started": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    "cycle_count": 0,
    "last_scan_time": "Never",
    "last_result": None,
    "exchange_diag": {
        "authenticated": None,
        "auth_message": "Initializing background diagnostics",
        "positions_success": None,
        "active_positions_count": None,
        "active_symbols": [],
        "positions_error": None,
        "updated_at": None,
    },
}
from src.config import DEMO_LEVERAGE, india_demo
_active_orchestrator = None


def proposal_history_status():
    from multiagent_team.proposal_history import ready
    return ready()

_paper_health = lambda: {"state": "not started"}

_HEALTH_PATHS = frozenset(["/", "/health", "/status", "/ping", "/healthz"])


def _fetch_exchange_diagnostics(client=None) -> dict:
    """Query Delta Exchange API for authentication and active positions diagnostics."""
    from src.delta_client import account_error, verified_positions
    conn_auth = False
    conn_msg = "Not tested"
    pos_success = False
    active = []
    pos_error = None

    try:
        if client is not None:
            api_client = client
        elif DeltaExchangeClient is not None:
            api_client = DeltaExchangeClient()
        else:
            from src.delta_client import DeltaExchangeClient as _DeltaClient
            api_client = _DeltaClient()
        conn = api_client.test_connection()
        conn_auth = conn.get("authenticated", False)
        conn_msg = conn.get("message", "")

        pos = api_client.get_positions()
        active = verified_positions(pos)
        pos_success = active is not None
        if not pos_success:
            pos_error = account_error(pos)
    except Exception:
        if not conn_auth:
            conn_msg = "Delta account diagnostics unavailable"
        pos_error = "Delta position diagnostics unavailable"

    return {
        "authenticated": conn_auth,
        "auth_message": conn_msg,
        "positions_success": pos_success,
        "active_positions_count": len(active) if pos_success else None,
        "active_symbols": [p.get("product_symbol") or p.get("symbol") for p in active] if pos_success else None,
        "positions_error": pos_error,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    }


def _read_cached_sentiment():
    """Read locally cached market sentiment state without making network calls."""
    try:
        sentiment_file = os.path.join(BASE_DIR, "state", "market_sentiment_state.json")
        if os.path.exists(sentiment_file):
            with open(sentiment_file, "r", encoding="utf-8") as sf:
                s_raw = json.load(sf)
                return {
                    "composite_score": s_raw.get("composite_score"),
                    "regime": s_raw.get("sentiment_regime"),
                    "fear_greed_index": s_raw.get("fear_greed_index"),
                    "fear_greed_classification": s_raw.get("fear_greed_classification"),
                    "articles_analyzed": s_raw.get("total_articles_analyzed"),
                    "posture_recommendation": s_raw.get("trading_posture_recommendation", "").split(":")[0],
                }
    except Exception:
        pass
    return None


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    """Non-blocking concurrent HTTP server safe for frequent uptime monitor pings."""
    allow_reuse_address = True
    daemon_threads = True


class HealthCheckHandler(BaseHTTPRequestHandler):
    def _parse_request(self):
        parsed = urlparse(self.path)
        clean_path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        return clean_path, query

    def _send_json(self, status_code: int, payload: dict):
        body = json.dumps(payload, indent=2).encode("utf-8")
        try:
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    _once_lock = threading.Lock()
    _sample_result = {}

    def do_POST(self):
        import hmac
        import re
        if (self.path != "/profile-check" or not _active_orchestrator or
                not os.getenv("RENDER_GIT_COMMIT") or time.time() > 1797798999):
            return self._send_json(404, {})
        bot = _active_orchestrator.telegram_bot
        if not bot.bot_token:
            return self._send_json(503, {})
        def proof(value):
            return hmac.digest(bot.bot_token.encode(), ("profiles-f824ab9c:"+value).encode(), "sha256").hex()
        if not hmac.compare_digest(proof("once"), self.headers.get("X-Check", "")):
            return self._send_json(403, {})
        m = _active_orchestrator.trailing_stop_manager
        owner = str(bot.chat_id).strip()
        subscribers = {str(row["chat_id"]).strip() for row in bot.subscriber_manager.get_active_subscribers(topic="levels")}
        guests = [cid for cid in subscribers if cid != owner and re.fullmatch("[0-9]+", cid)
                  and hmac.compare_digest(proof("guest"+cid), self.headers.get("X-Guest",""))]
        if len(guests)!=1 or not hmac.compare_digest(proof("admin"+owner),self.headers.get("X-Admin","")):
            return self._send_json(409, {"owner_match":proof("admin"+owner)==self.headers.get("X-Admin"),"guest_match":bool(guests)})
        with self._once_lock:
            if not self._sample_result:
                self._sample_result["started"] = True
                from paper_scalp.alerts import Gate
                gate = Gate(bot)
                for profile, symbol in (("regular","BTCUSD"), ("scalp","ETHUSD")):
                    trade = dict(symbol=symbol, side="buy", strategy="TEST ONLY", entry_price=100,
                                 stop_loss_price=99, take_profit_price=102)
                    if profile == "scalp":
                        trade.update(scalp_history={}, approve_by="TEST ONLY")
                    text = ("🧪 <b>TEST ONLY · NO ORDER · FICTIONAL PRICES</b>\n"
                            + bot.format_subscriber_trade_proposal_card(trade).partition("📊 <b>Backtest")[0]
                            + "\n<i>Delivery test only. No action needed.</i>")
                    for role, chat in (("owner",owner), ("subscriber",guests[0])):
                        start = time.monotonic()
                        try:
                            if role == "owner" and profile == "scalp":
                                mid = gate.send(text)
                            else:
                                mid = bot.send_message(text, chat_id=chat, reply_markup=None)
                            accepted = type(mid) is int and mid>0
                        except Exception:
                            accepted = False
                        self._sample_result[profile+"_"+role] = dict(
                            accepted=accepted, seconds=round(time.monotonic()-start,3))
            return self._send_json(200,self._sample_result)

    def do_HEAD(self):
        clean_path, _ = self._parse_request()
        if clean_path in _HEALTH_PATHS:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            try:
                self.send_response(404)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self):
        clean_path, query = self._parse_request()
        if clean_path in _HEALTH_PATHS:
            from src.telegram_transport import telegram_health

            live_flag = any(
                val.lower() in ("1", "true", "yes")
                for key in ("live", "diag", "full")
                for val in query.get(key, [])
            )
            if live_flag:
                diag = _fetch_exchange_diagnostics()
                scanner_status["exchange_diag"] = diag
                diag_mode = "live"
            else:
                diag = scanner_status.get("exchange_diag") or {}
                diag_mode = "cached"

            response_data = {
                "bot": "Delta Exchange Multi-Agent 24/7 Trading Bot",
                "version": "2.0.0-institutional",
                "revision": os.getenv("RENDER_GIT_COMMIT", "")[:12] or None,
                "architecture": "6-Layer 11-Agent System",
                "status": scanner_status["status"],
                "cycles_completed": scanner_status["cycle_count"],
                "paper_scalp": _paper_health(),
                "regular_trailing_age_s": {
                    s: int(time.time()-p["last_trailing_check"]) if p.get("last_trailing_check") else None
                    for s, p in (dict(_active_orchestrator.trailing_stop_manager.state).items()
                                 if _active_orchestrator else ())
                    if s in ("BTCUSD", "ETHUSD") and not p.get("pending_exit")
                },
                "history_ready": proposal_history_status(),
                "revision": os.getenv("RENDER_GIT_COMMIT","")[:10],
                "demo_leverage": DEMO_LEVERAGE if _active_orchestrator and india_demo(_active_orchestrator.client) else None,
                "entry_symbols": list(_active_orchestrator.symbols) if _active_orchestrator else [],
                "last_scan_status": scanner_status.get("last_scan_status"),
                "daily": scanner_status.get("daily"),
                "last_scan": scanner_status["last_scan_time"],
                "telegram": {
                    "configured": scanner_status.get("telegram_configured"),
                    "startup_acknowledged": scanner_status.get("telegram_startup_ack"),
                    "methods": telegram_health(),
                },
                "uptime_started": scanner_status["uptime_started"],
                "diagnostics_mode": diag_mode,
                "diagnostics_updated_at": diag.get("updated_at"),
                "authenticated": diag.get("authenticated"),
                "auth_message": diag.get("auth_message"),
                "news_sentiment": _read_cached_sentiment(),
                "positions_success": diag.get("positions_success"),
                "active_positions_count": diag.get("active_positions_count"),
                "active_symbols": diag.get("active_symbols", []),
                "positions_error": diag.get("positions_error"),
            }
            self._send_json(200, response_data)
        elif clean_path == "/trigger-morning-news":
            ok = False
            try:
                if _active_orchestrator:
                    ok = _active_orchestrator.check_and_dispatch_daily_morning_briefing(force=True)
            except Exception as ex:
                logger.error(f"/trigger-morning-news error: {ex}")
            self._send_json(200, {"triggered": True, "dispatched": bool(ok)})
        elif clean_path == "/trigger-levels":
            ok = False
            try:
                if _active_orchestrator:
                    ok = _active_orchestrator.check_and_dispatch_daily_market_levels(force=True)
            except Exception as ex:
                logger.error(f"/trigger-levels error: {ex}")
            self._send_json(200, {"triggered": True, "dispatched": bool(ok)})
        else:
            self._send_json(404, {"error": "Not found", "path": clean_path})

    def log_message(self, format, *args):
        # Silence routine healthcheck logs to keep console clean
        return


def run_telegram_command_listener(orchestrator):
    """
    Dedicated background listener thread that polls and responds to Telegram
    slash commands (/chart, /levels, /news, /scan, /status, /positions, etc.)
    instantaneously without waiting for 24/7 market analysis cycles or confirmation windows.
    """
    logger.info("Dedicated Telegram command listener thread active (polling every 1.0s).")
    while True:
        try:
            orchestrator.telegram_bot.process_incoming_commands(orchestrator)
        except Exception as e:
            logger.error(f"Telegram command listener loop error: {e}")
        time.sleep(1.0)


def _check_scheduled_broadcasts(orchestrator):
    """Check and dispatch Daily Morning News (10:00 AM IST + catch-up) and Daily Key Levels Radar."""
    try:
        orchestrator.check_and_dispatch_daily_morning_briefing()
    except Exception as me:
        logger.warning(f"Scheduled morning news check error: {me}")
    try:
        orchestrator.check_and_dispatch_daily_market_levels()
    except Exception as ke:
        logger.warning(f"Scheduled key levels check error: {ke}")


def _send_startup_when_available(telegram, message):
    """Defer this one startup notice while normal polling shows a gateway outage."""
    from src.telegram_transport import telegram_health

    if not telegram.enabled:
        return
    while True:
        error = telegram_health().get("getUpdates", {}).get("last_error")
        if error not in {"read_timeout", "connect_timeout", "network_error", "http_502", "http_503", "http_504"}:
            break
        time.sleep(5)
    scanner_status["telegram_startup_ack"] = telegram.send_message(message)


def run_scanner_loop():
    """Background scanner thread that runs the 24/7 multi-agent trading loop."""
    global _active_orchestrator, DeltaExchangeClient
    time.sleep(1)  # Allow HTTP server to bind port immediately first
    if DeltaExchangeClient is None:
        from src.delta_client import DeltaExchangeClient as _DeltaClient
        DeltaExchangeClient = _DeltaClient
    from src.telegram_notifier import TelegramNotifier
    from multiagent_team.orchestrator import MultiAgentTradingOrchestrator

    client = DeltaExchangeClient()
    telegram = TelegramNotifier()
    scanner_status["telegram_configured"] = telegram.enabled
    orchestrator = MultiAgentTradingOrchestrator(client=client, interactive=False)
    # Keep subscriber fan-out off the stop monitor and preserve notification order.
    from concurrent.futures import ThreadPoolExecutor
    orchestrator.trailing_stop_manager.level_dispatch = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="stop-alerts")
    _active_orchestrator = orchestrator
    from multiagent_team import proposal_history
    proposal_history.start()

    # Start dedicated Telegram command listener thread so slash commands (/chart, /status, etc.)
    # are handled instantaneously even while trading cycles or order proposals are active.
    tg_thread = threading.Thread(target=run_telegram_command_listener, args=(orchestrator,), daemon=True)
    tg_thread.start()

    # Separate demo-only proposals share the existing Telegram listener.
    global _paper_health
    try:
        from paper_scalp.alerts import snapshot, start
        _paper_health = snapshot
        start(orchestrator)
    except Exception as exc:
        logger.warning("Paper alerts unavailable (%s)", type(exc).__name__)

    interval = int(os.getenv("SCAN_INTERVAL_SECONDS", "120"))
    scanner_status["status"] = "ACTIVE_SCANNING"
    logger.info(f"24/7 Scanner thread active. Scan cadence: every {interval}s.")

    # Send startup confirmation to Telegram
    startup_msg = (
        "🤖 <b>[DELTA MULTI-AGENT BOT ONLINE & 24/7 SCANNING]</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "• <b>Status:</b> 🟢 <b>RUNNING ON CLOUD</b>\n"
        "• <b>Primary Focus:</b> 🌟 <b>BTC, ETH</b>\n"
        "• <b>2-Way Confirmation:</b> ✅ <b>STRICTLY REQUIRED</b>\n"
        "  <i>(Zero trades will execute without your Telegram click)</i>\n"
        "• <b>Trailing Stop Loss:</b> 🛡️ <b>ACTIVE (10s between scans)</b>\n"
        "  <i>Starts at +1.2R · 2R → SL +1R · 3R → SL +2R · 4R → SL +3R</i>\n"
        "• <b>Interactive Commands Active:</b>\n"
        "  Type <code>/trade</code>, <code>/levels</code>, <code>/chart</code>, <code>/news</code>, <code>/status</code>, <code>/positions</code> anytime!\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "⚡ <i>Actively scanning charts 24/7. Check protection with /positions.</i>"
    )
    threading.Thread(target=_send_startup_when_available, args=(telegram, startup_msg),
                     daemon=True, name="telegram-startup").start()

    # Immediately verify scheduled daily news / levels broadcasts on startup
    _check_scheduled_broadcasts(orchestrator)
    scanner_status["exchange_diag"] = _fetch_exchange_diagnostics(client)

    logger.info("Silent 24/7 background scanner engaged. Push notifications sent ONLY on trade proposals & execution exits.")

    while True:
        try:
            result = orchestrator.run_trading_cycle()
            scanner_status["cycle_count"] += 1
            scanner_status["last_scan_time"] = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
            scanner_status["last_scan_status"] = result.get("code") or result.get("status")
            scanner_status["daily"] = orchestrator.system_monitor.daily_report()
            scanner_status["exchange_diag"] = _fetch_exchange_diagnostics(client)
        except Exception as e:
            scanner_status["last_scan_status"] = "ERROR"
            scanner_status["daily"] = orchestrator.system_monitor.daily_report()
            logger.error(f"Scanner exception: {e}", exc_info=True)
        finally:
            gc.collect()

        # Monitor trailing stops (10s) & scheduled news/levels broadcasts (30s)
        elapsed = 0
        trailing_tick = 0
        broadcast_tick = 0
        while elapsed < interval:
            time.sleep(2)
            elapsed += 2
            trailing_tick += 2
            broadcast_tick += 2
            try:
                if trailing_tick >= 10:
                    orchestrator.trailing_stop_manager.check_and_update_trailing_stops()
                    trailing_tick = 0
                if broadcast_tick >= 30:
                    _check_scheduled_broadcasts(orchestrator)
                    broadcast_tick = 0
            except Exception as e:
                logger.error(f"Background tick error: {e}")


def main():
    port = int(os.getenv("PORT", "8080"))
    logger.info(f"Starting cloud web server on port {port}...")

    # Bind HTTP server immediately for Render / UptimeRobot health pings
    httpd = ReusableThreadingHTTPServer(("0.0.0.0", port), HealthCheckHandler)
    logger.info(f"Healthcheck server listening on http://0.0.0.0:{port}/health")

    # Start background scanner thread
    scanner_thread = threading.Thread(target=run_scanner_loop, daemon=True)
    scanner_thread.start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Server halted.")


if __name__ == "__main__":
    main()

