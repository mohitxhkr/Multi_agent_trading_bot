"""
Delta Exchange API Client with HMAC-SHA256 Authentication.
Supports Delta Exchange India, Global, and Testnet environments.
Provides high-level trading, market data, and portfolio methods.
"""

import time
import hmac
import hashlib
import json
import os
import math
import urllib.parse
from typing import Dict, List, Any, Optional, Union
import requests
# pyrefly: ignore[missing-import]
from dotenv import load_dotenv

load_dotenv()


def account_error(response):
    """Short, Telegram-safe diagnostics without gateway HTML or credential context."""
    response = response if isinstance(response, dict) else {}
    status = response.get("status_code")
    error = response.get("error")
    code = error.get("code") if isinstance(error, dict) else error
    if isinstance(status, int) and status >= 500:
        return f"Delta account service unavailable (HTTP {status})"
    if status == 429:
        return "Delta rate limit reached (HTTP 429)"
    if code == "ip_not_whitelisted":
        return "Delta rejected the server IP. Check the allowed outbound IPs for this key"
    if code in ("invalid_api_key", "MISSING_API_CREDENTIALS"):
        return "Check the Delta API key and account environment"
    if code in ("SignatureExpired", "signature_expired"):
        return "Delta signature expired. Check server clock and network delay"
    if code == "NETWORK_ERROR":
        detail = error.get("detail") if isinstance(error, dict) else None
        suffix = f" ({detail})" if detail in ("timeout", "ssl", "dns", "connection") else ""
        return f"Delta account connection failed{suffix}"
    if isinstance(status, int) and status >= 400:
        return f"Delta account request failed (HTTP {status})"
    return "Delta account response missing or invalid"


def verified_positions(response):
    """Return active rows or None. Only a valid empty snapshot means flat."""
    if not isinstance(response, dict) or response.get("success") is not True:
        return None
    rows = response.get("result")
    if not isinstance(rows, list):
        return None
    active = []
    for row in rows:
        if not isinstance(row, dict) or isinstance(row.get("size"), bool):
            return None
        try:
            size = float(row.get("size"))
        except (ValueError, TypeError, OverflowError):
            return None
        if not math.isfinite(size):
            return None
        if size:
            symbol = row.get("product_symbol") or row.get("symbol")
            if not isinstance(symbol, str) or not symbol.strip():
                return None
            active.append(row)
    return active


class DeltaExchangeClient:
    """
    Authenticated client for Delta Exchange REST API v2.
    """

    ENV_URLS = {
        "india": "https://api.india.delta.exchange",
        "global": "https://api.delta.exchange",
        "testnet": "https://testnet-api.delta.exchange",
        "testnet_india": "https://cdn-ind.testnet.deltaex.org",
    }

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        environment: str = "india",
        base_url: Optional[str] = None,
        timeout: int = 15,
    ):
        self.api_key = (api_key or os.getenv("DELTA_API_KEY") or "").strip()
        self.api_secret = (api_secret or os.getenv("DELTA_API_SECRET") or "").strip()
        self.environment = (os.getenv("DELTA_ENVIRONMENT") or environment).lower()
        
        if base_url:
            self.base_url = base_url.rstrip("/")
        else:
            custom_url = os.getenv("DELTA_BASE_URL")
            if custom_url:
                self.base_url = custom_url.rstrip("/")
            else:
                self.base_url = self.ENV_URLS.get(self.environment, self.ENV_URLS["india"])

        self.timeout = timeout
        market_url = os.getenv("DELTA_MARKET_DATA_URL", "").strip()
        if not market_url and os.getenv("USE_REAL_MARKET_DATA", "true").lower() == "true":
            market_url = self.ENV_URLS["india"]
        self.market_data_base_url = (market_url or self.base_url).rstrip("/")
        self.session = requests.Session()
        proxy_url = (os.getenv("DELTA_PROXY_URL") or "").strip()
        if proxy_url:
            self.session.proxies.update({"http": proxy_url, "https": proxy_url})
        self._products_cache: Dict[str, Dict[str, Any]] = {}
        self._market_products_cache = {}
        self._product_id_map: Dict[str, int] = {}
        self._cache_timestamp = 0

    def _generate_signature(self, method: str, timestamp: str, path: str, query_string: str, body: str) -> str:
        """
        Construct signature payload: Method + Timestamp + Path + QueryString + Body
        and hash with HMAC-SHA256 hex digest.
        """
        signature_data = f"{method}{timestamp}{path}{query_string}{body}"
        secret_bytes = self.api_secret.encode("utf-8")
        message_bytes = signature_data.encode("utf-8")
        return hmac.new(secret_bytes, message_bytes, hashlib.sha256).hexdigest()

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        authenticated: bool = True,
        base_url_override: Optional[str] = None,
        single_attempt: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute signed HTTP request to Delta Exchange API.
        """
        method = method.upper()
        
        # Build query string
        query_string = ""
        if params:
            # Clean None values and encode
            clean_params = {k: v for k, v in params.items() if v is not None}
            if clean_params:
                query_string = "?" + urllib.parse.urlencode(clean_params)

        target_base = (base_url_override or self.base_url).rstrip("/")
        endpoint_url = f"{target_base}{path}{query_string}"
        
        # Build payload body string
        body = ""
        if payload is not None:
            # Ensure separators match wire formatting without extra whitespace
            body = json.dumps(payload, separators=(",", ":"))

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Delta-Exchange-MCP-Client/1.0"
        }

        if authenticated:
            if not self.api_key or not self.api_secret:
                return {
                    "success": False,
                    "error": {
                        "code": "MISSING_API_CREDENTIALS",
                        "message": "Delta Exchange API Key and API Secret must be set in .env or passed to client."
                    }
                }
            headers["api-key"] = self.api_key

        max_attempts = 3 if method == "GET" else 2
        for attempt in range(max_attempts):
            if authenticated:
                # Delta expires signed requests after five seconds. Sign each attempt.
                timestamp = str(int(time.time()))
                headers = {**headers, "timestamp": timestamp,
                           "signature": self._generate_signature(method, timestamp, path, query_string, body)}
            try:
                response = self.session.request(
                    method=method,
                    url=endpoint_url,
                    headers=headers,
                    data=body if (method in ["POST", "PUT", "DELETE"] and body) else None,
                    timeout=self.timeout
                )

                if method == "GET" and response.status_code in (502, 503, 504) and attempt < max_attempts - 1:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                if response.status_code == 429 and attempt < max_attempts - 1 and not single_attempt:
                    time.sleep(1.5 * (attempt + 1))
                    continue

                try:
                    data = response.json()
                except ValueError:
                    return {
                        "success": False,
                        "status_code": response.status_code,
                        "error": {"code": "INVALID_JSON", "message": f"Non-JSON exchange response (HTTP {response.status_code})"}
                    }

                if not isinstance(data, dict):
                    return {"success": False, "status_code": response.status_code,
                            "error": {"code": "INVALID_RESPONSE"}}

                if response.status_code >= 400:
                    return {
                        "success": False,
                        "status_code": response.status_code,
                        "error": data.get("error", data)
                    }

                return data

            except requests.exceptions.RequestException as e:
                err_name = type(e).__name__.lower()
                if isinstance(e, requests.exceptions.Timeout) or "timeout" in err_name:
                    detail = "timeout"
                elif isinstance(e, requests.exceptions.SSLError) or "ssl" in err_name:
                    detail = "ssl"
                elif "name" in str(e).lower() or "dns" in str(e).lower() or "resolve" in str(e).lower():
                    detail = "dns"
                else:
                    detail = "connection"
                # Reset stale keep-alive socket before retrying idempotent GET requests.
                if method == "GET" and attempt < max_attempts - 1:
                    try:
                        self.session.close()
                    except Exception:
                        pass
                    self.session = requests.Session()
                    time.sleep(0.8 * (attempt + 1))
                    continue
                return {
                    "success": False,
                    "error": {
                        "code": "NETWORK_ERROR",
                        "detail": detail,
                        "message": str(e)
                    }
                }

    # -------------------------------------------------------------------------
    # Product Discovery & Cache
    # -------------------------------------------------------------------------
    def load_products(self, force_refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        """Fetch and cache all tradable products from Delta Exchange."""
        now = time.time()
        if not force_refresh and self._products_cache and (now - self._cache_timestamp < 3600):
            return self._products_cache

        res = self._request("GET", "/v2/products", authenticated=False)
        if res.get("success") and "result" in res:
            self._products_cache = {}
            self._product_id_map = {}
            for item in res["result"]:
                symbol = item.get("symbol")
                pid = item.get("id")
                if symbol and pid:
                    self._products_cache[symbol] = item
                    self._product_id_map[symbol] = pid
            self._cache_timestamp = now
            
        return self._products_cache

    def resolve_symbol(self, symbol: str) -> str:
        """
        Automatically resolve symbols between Delta India (e.g. BTCUSD) and Delta Global (e.g. BTCUSDT).
        Also maps commodity & gold aliases such as XAUUSD / GOLD -> XAUTUSD / PAXGUSD.
        """
        sym = symbol.strip().upper()
        self.load_products()

        # Handle Gold / Commodity aliases
        if sym in ["XAUUSD", "GOLD", "GOLDUSD", "XAU"]:
            if "XAUTUSD" in self._products_cache:
                return "XAUTUSD"
            if "PAXGUSD" in self._products_cache:
                return "PAXGUSD"
        if sym in ["PAXG", "PAXGUSD"]:
            if "PAXGUSD" in self._products_cache:
                return "PAXGUSD"
        if sym in ["XAUT", "XAUTUSD"]:
            if "XAUTUSD" in self._products_cache:
                return "XAUTUSD"

        if sym in self._products_cache:
            return sym
        if sym.endswith("USDT") and sym[:-1] in self._products_cache:
            return sym[:-1]
        if sym.endswith("USD") and (sym + "T") in self._products_cache:
            return sym + "T"
        return sym

    def get_product_info(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Get product metadata by symbol (e.g. 'BTCUSDT' or 'BTCUSD')."""
        resolved = self.resolve_symbol(symbol)
        return self._products_cache.get(resolved)

    @property
    def india_demo_with_live_data(self) -> bool:
        """Only the known India demo endpoint may translate live signal prices."""
        return (self.base_url == self.ENV_URLS["testnet_india"]
                and self.market_data_base_url == self.ENV_URLS["india"])

    def get_market_product_info(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Use the same venue and contract as get_candles and get_funding_history."""
        if self.market_data_base_url == self.base_url:
            return self.get_product_info(symbol)
        resolved = self.resolve_symbol(symbol)
        key = (self.market_data_base_url, resolved)
        now = time.monotonic()
        cached = self._market_products_cache.get(key)
        if cached and now - cached[0] < 3600:
            return cached[1]
        response = self._request(
            "GET", f"/v2/products/{urllib.parse.quote(resolved, safe='')}",
            authenticated=False, base_url_override=self.market_data_base_url)
        product = response.get("result") if response and response.get("success") else None
        if not isinstance(product, dict) or product.get("symbol") != resolved:
            return None
        self._market_products_cache[key] = (now, product)
        return product

    def get_product_id(self, symbol: str) -> Optional[int]:
        """Convert symbol to product_id integer."""
        resolved = self.resolve_symbol(symbol)
        return self._product_id_map.get(resolved)

    def get_tick_size(self, symbol: str) -> float:
        """Get product minimum price tick size as float."""
        pinfo = self.get_product_info(symbol)
        if pinfo and pinfo.get("tick_size"):
            try:
                return float(pinfo["tick_size"])
            except (ValueError, TypeError):
                pass
        return 0.01

    def round_to_tick(self, symbol: str, price: float) -> float:
        """
        Round price strictly to the contract's tick size increments.
        Guarantees orders are not rejected by Delta Exchange for tick size invalidity.
        """
        tick = self.get_tick_size(symbol)
        if tick <= 0:
            return round(price, 2)

        tick_str = f"{tick:.8f}".rstrip("0")
        if "." in tick_str:
            decimals = len(tick_str.split(".")[1])
        else:
            decimals = 0

        steps = round(price / tick)
        rounded = steps * tick
        return round(rounded, decimals)

    def get_max_leverage(self, symbol: str) -> int:
        """
        Get maximum permissible leverage for a contract product.
        Authoritatively inspects ui_config leverage slider values, initial_margin, and default_leverage.
        Defaults defensively to 20 for metals/alts or 50 for BTC.
        """
        pinfo = self.get_product_info(symbol)
        resolved = self.resolve_symbol(symbol).upper()
        default_fallback = 50 if "BTC" in resolved else 20
        if not pinfo:
            return default_fallback

        # 1. Authoritative: ui_config leverage slider values (exact exchange max)
        ui_config = pinfo.get("ui_config") or {}
        slider_vals = ui_config.get("leverage_slider_values")
        if slider_vals and isinstance(slider_vals, list) and len(slider_vals) > 0:
            try:
                val = int(float(slider_vals[-1]))
                if val > 0:
                    return val
            except (ValueError, TypeError):
                pass

        # 2. Check max_leverage field if explicitly provided
        if pinfo.get("max_leverage"):
            try:
                val = int(float(pinfo["max_leverage"]))
                if val > 0:
                    return val
            except (ValueError, TypeError):
                pass

        # 3. Check initial_margin: 100 / initial_margin
        if pinfo.get("initial_margin"):
            try:
                im = float(pinfo["initial_margin"])
                if im > 0:
                    return int(100.0 / im)
            except (ValueError, TypeError):
                pass

        # 4. Check default_leverage
        if pinfo.get("default_leverage"):
            try:
                val = int(float(pinfo["default_leverage"]))
                if val > 0:
                    return val
            except (ValueError, TypeError):
                pass

        return default_fallback

    # -------------------------------------------------------------------------
    # Diagnostics & Connectivity
    # -------------------------------------------------------------------------
    def test_connection(self) -> Dict[str, Any]:
        """Check public connection and API credentials validity."""
        public_res = self._request("GET", "/v2/products", authenticated=False)
        public_ok = public_res.get("success", False)
        
        auth_ok = False
        auth_msg = ""
        account_data = None
        
        if self.api_key and self.api_secret:
            auth_res = self._request("GET", "/v2/wallet/balances", authenticated=True)
            if auth_res.get("success") and isinstance(auth_res.get("result"), list):
                auth_ok = True
                auth_msg = "Authenticated successfully with Delta Exchange."
                account_data = auth_res.get("result")
            else:
                auth_msg = account_error(auth_res)
        else:
            auth_msg = "API credentials not configured yet."

        return {
            "environment": self.environment,
            "base_url": self.base_url,
            "public_api_connected": public_ok,
            "authenticated": auth_ok,
            "message": auth_msg,
            "account_balances": account_data
        }

    # -------------------------------------------------------------------------
    # Account & Portfolio Endpoints
    # -------------------------------------------------------------------------
    def get_wallet_balances(self) -> Dict[str, Any]:
        """Get account wallet balances across assets (USDT, BTC, etc.)."""
        return self._request("GET", "/v2/wallet/balances", authenticated=True)

    def get_positions(self) -> Dict[str, Any]:
        """Get all active margined futures and options positions."""
        return self._request("GET", "/v2/positions/margined", authenticated=True)

    def get_open_orders(self, symbol: Optional[str] = None, *, include_pending: bool = False) -> Dict[str, Any]:
        """Get open/pending orders."""
        params = {"states": "open,pending", "page_size": 100} if include_pending else {"state": "open"}
        if symbol:
            pid = self.get_product_id(symbol)
            if pid:
                params["product_id"] = pid
        return self._request("GET", "/v2/orders", params=params, authenticated=True)

    def get_order_history(self, symbol: Optional[str] = None, page_size: int = 20) -> Dict[str, Any]:
        """Get order execution history."""
        params = {"page_size": page_size}
        if symbol:
            pid = self.get_product_id(symbol)
            if pid:
                params["product_id"] = pid
        return self._request("GET", "/v2/orders/history", params=params, authenticated=True)

    def get_funding_cost(self, symbol: str, start: float, end: float) -> Optional[float]:
        """Return net funding paid in settlement currency, or None if incomplete."""
        product = self.get_product_id(symbol)
        if not product:
            return None
        params = {"start_time": int(start * 1e6), "end_time": int(end * 1e6),
                  "transaction_types": "funding", "page_size": 100}
        response = self._request("GET", "/v2/wallet/transactions", params=params, authenticated=True)
        rows = response.get("result")
        if (not response.get("success") or not isinstance(rows, list)
                or (response.get("meta") or {}).get("after") or len(rows) >= 100):
            return None
        cost = 0.0
        for row in rows:
            if row.get("transaction_type") != "funding" or not row.get("product_id"):
                return None
            if str(row["product_id"]) == str(product):
                if row.get("asset_symbol") not in ("USD", "USDT"):
                    return None
                cost -= float(row["amount"])
        return cost

    def get_fills(self, symbol: Optional[str] = None, page_size: int = 20) -> Dict[str, Any]:
        """Get recent trade fills, filtered by symbol if specified."""
        params = {"page_size": page_size}
        if symbol:
            pid = self.get_product_id(symbol)
            if pid:
                params["product_id"] = pid
        res = self._request("GET", "/v2/fills", params=params, authenticated=True)
        if symbol and res.get("success") and isinstance(res.get("result"), list):
            target_sym = self.resolve_symbol(symbol).upper()
            filtered = [
                f for f in res["result"]
                if str(f.get("product_symbol") or (f.get("product", {}) or {}).get("symbol") or "").upper() == target_sym
            ]
            res["result"] = filtered
        return res

    # -------------------------------------------------------------------------
    # Market Data Endpoints (Uses Real Production Market Data when configured)
    # -------------------------------------------------------------------------
    def get_ticker(self, symbol: str, use_execution_venue: bool = False) -> Dict[str, Any]:
        """Get real-time ticker data (mark price, 24h stats, funding rate)."""
        resolved = self.resolve_symbol(symbol)
        base_override = self.base_url if use_execution_venue else getattr(self, "market_data_base_url", self.base_url)
        return self._request("GET", f"/v2/tickers/{resolved}", authenticated=False, base_url_override=base_override)

    def get_all_tickers(self) -> Dict[str, Any]:
        """Get tickers for all live contracts."""
        base_override = getattr(self, "market_data_base_url", self.base_url)
        return self._request("GET", "/v2/tickers", authenticated=False, base_url_override=base_override)

    def get_orderbook(self, symbol: str) -> Dict[str, Any]:
        """Get Level 2 orderbook for symbol."""
        resolved = self.resolve_symbol(symbol)
        base_override = getattr(self, "market_data_base_url", self.base_url)
        return self._request("GET", f"/v2/l2orderbook/{resolved}", authenticated=False, base_url_override=base_override)

    def get_funding_history(self, symbol: str, start: int, end: int) -> Dict[int, float]:
        """Hourly FUNDING closes in percentage points, keyed by UTC seconds."""
        resolved = self.resolve_symbol(symbol)
        rates = {}
        while start <= end:
            last = min(end, start + 1900 * 3600 - 1)
            response = self._request(
                "GET", "/v2/history/candles", authenticated=False,
                base_url_override=getattr(self, "market_data_base_url", self.base_url),
                params={"symbol": f"FUNDING:{resolved}", "resolution": "1h",
                        "start": start, "end": last})
            if not response or not response.get("success"):
                raise ValueError("Funding history unavailable")
            for row in response["result"]:
                ts, rate = int(row["time"]), float(row["close"])
                if not start <= ts <= last:
                    continue
                if (ts % 3600 or not math.isfinite(rate) or abs(rate) >= 100
                        or rates.get(ts, rate) != rate):
                    raise ValueError("Invalid funding history")
                rates[ts] = rate
            start = last + 1
        return rates

    def get_candles(
        self,
        symbol: str,
        resolution: str = "60",
        from_time: Optional[int] = None,
        to_time: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Get OHLCV candlestick data.
        Allowed resolutions: 1, 3, 5, 15, 30, 60, 120, 240, 360, D, W
        """
        resolved = self.resolve_symbol(symbol)
        now = int(time.time())
        end = to_time if to_time is not None else now
        # Default lookback 100 periods
        res_seconds_map = {
            "1": 60, "3": 180, "5": 300, "15": 900, "30": 1800,
            "60": 3600, "120": 7200, "240": 14400, "360": 21600,
            "D": 86400, "W": 604800
        }
        step_sec = res_seconds_map.get(str(resolution), 3600)
        start = from_time if from_time is not None else (end - (step_sec * 100))

        params = {
            "symbol": resolved,
            "resolution": resolution,
            "from": start,
            "to": end
        }
        base_override = getattr(self, "market_data_base_url", self.base_url)
        return self._request("GET", "/v2/chart/history", params=params, authenticated=False, base_url_override=base_override)

    def get_options_chain(self, underlying_asset: str = "BTC") -> Dict[str, Any]:
        """
        Get options contracts with Greeks (Delta, Gamma, Vega, Theta) and IV.
        """
        params = {
            "contract_types": "call_options,put_options",
            "underlying_asset_symbols": underlying_asset.upper()
        }
        base_override = getattr(self, "market_data_base_url", self.base_url)
        return self._request("GET", "/v2/tickers", params=params, authenticated=False, base_url_override=base_override)

    # -------------------------------------------------------------------------
    # Trading & Execution Endpoints
    # -------------------------------------------------------------------------
    def set_leverage(self, symbol: str, leverage: int) -> Dict[str, Any]:
        """
        Set leverage for a contract product (e.g. 5 for 5x).
        Clamps requested leverage to product maximum so Delta Exchange never rejects
        the call with 'max_leverage_exceeded'.
        """
        pid = self.get_product_id(symbol)
        if not pid:
            return {"success": False, "error": f"Symbol {symbol} not found in product cache"}

        max_lev = self.get_max_leverage(symbol)
        clamped_lev = min(int(leverage), max_lev) if max_lev > 0 else int(leverage)
        clamped_lev = max(1, clamped_lev)

        payload = {"leverage": str(clamped_lev)}
        return self._request("POST", f"/v2/products/{pid}/orders/leverage", payload=payload, authenticated=True)

    def get_order_by_client_id(self, client_order_id: str, symbol: Optional[str] = None) -> Dict[str, Any]:
        """
        Query Delta Exchange to find an order by client_order_id.
        First checks open orders, then order history.
        """
        if not client_order_id:
            return {"success": False, "error": "client_order_id is required"}

        # 1. Check open orders
        open_res = self.get_open_orders(symbol=symbol)
        if open_res.get("success"):
            for order in open_res.get("result", []):
                if order.get("client_order_id") == client_order_id:
                    return {"success": True, "result": order, "source": "open_orders"}

        # 2. Check recent order history
        hist_res = self.get_order_history(symbol=symbol, page_size=50)
        if hist_res.get("success"):
            for order in hist_res.get("result", []):
                if order.get("client_order_id") == client_order_id:
                    return {"success": True, "result": order, "source": "order_history"}

        return {"success": False, "error": "Order not found with client_order_id", "client_order_id": client_order_id}

    def place_order(
        self,
        symbol: str,
        size: int,
        side: str,
        order_type: str = "limit_order",
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        client_order_id: Optional[str] = None,
        time_in_force: str = "gtc",
        post_only: bool = False,
        reduce_only: bool = False,
    ) -> Dict[str, Any]:
        """
        Place standard order on Delta Exchange.
        order_type: 'market_order', 'limit_order', 'stop_market_order', 'stop_limit_order'
        side: 'buy' or 'sell'
        size: number of contracts (integer)
        """
        pid = self.get_product_id(symbol)
        if not pid:
            return {"success": False, "error": f"Product not found for symbol {symbol}"}

        payload: Dict[str, Any] = {
            "product_id": pid,
            "size": int(size),
            "side": side.lower(),
            "order_type": order_type.lower(),
            "time_in_force": time_in_force.lower(),
            "post_only": post_only,
            "reduce_only": reduce_only
        }

        if client_order_id:
            payload["client_order_id"] = str(client_order_id)

        if limit_price is not None:
            payload["limit_price"] = str(limit_price)

        if stop_price is not None:
            payload["stop_price"] = str(stop_price)

        return self._request("POST", "/v2/orders", payload=payload, authenticated=True,
                             single_attempt=time_in_force.lower() == "ioc")

    def place_bracket_order(
        self,
        symbol: str,
        size: int,
        side: str,
        order_type: str = "limit_order",
        limit_price: Optional[float] = None,
        stop_loss_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
        client_order_id: Optional[str] = None,
        post_only: bool = False,
        ioc: bool = False,
    ) -> Dict[str, Any]:
        """
        Place order with attached protective bracket Stop-Loss and Take-Profit.
        Supports both limit_order and market_order executions.
        """
        pid = self.get_product_id(symbol)
        if not pid:
            return {"success": False, "error": f"Product not found for symbol {symbol}"}

        payload: Dict[str, Any] = {
            "product_id": pid,
            "size": int(size),
            "side": side.lower(),
            "order_type": order_type.lower(),
            "time_in_force": "ioc" if ioc else "gtc"
        }

        if client_order_id:
            payload["client_order_id"] = str(client_order_id)

        if limit_price is not None and order_type.lower() == "limit_order":
            payload["limit_price"] = str(self.round_to_tick(symbol, limit_price))

        if stop_loss_price is not None:
            sl_tick = self.round_to_tick(symbol, stop_loss_price)
            payload["bracket_stop_loss_price"] = str(sl_tick)
            if not post_only and symbol not in ("BTCUSD", "ETHUSD"):
                payload["bracket_stop_loss_limit_price"] = str(sl_tick)

        if take_profit_price is not None:
            tp_tick = self.round_to_tick(symbol, take_profit_price)
            payload["bracket_take_profit_price"] = str(tp_tick)
            if not post_only:
                payload["bracket_take_profit_limit_price"] = str(tp_tick)

        payload["bracket_stop_trigger_method"] = "mark_price"
        if post_only:
            payload["post_only"] = True
        if post_only or ioc:
            return self._request("POST", "/v2/orders", payload=payload, authenticated=True, single_attempt=True)

        return self._request("POST", "/v2/orders", payload=payload, authenticated=True)

    def place_protective_stop(
        self,
        symbol: str,
        size: int,
        side: str,
        stop_price: float,
        client_order_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Place a dedicated reduce-only stop-loss order to ensure an open position is protected.
        On Delta Exchange, stop orders use order_type='market_order' with stop_order_type='stop_loss_order'.
        """
        pid = self.get_product_id(symbol)
        if not pid:
            return {"success": False, "error": f"Product not found for symbol {symbol}"}

        stop_side = "sell" if side.lower() == "buy" else "buy"
        sl_tick = self.round_to_tick(symbol, stop_price)
        payload = {
            "product_id": pid,
            "size": int(size),
            "side": stop_side,
            "order_type": "market_order",
            "stop_order_type": "stop_loss_order",
            "stop_price": str(sl_tick),
            "stop_trigger_method": "mark_price",
            "time_in_force": "gtc",
            "reduce_only": True
        }
        if client_order_id:
            payload["client_order_id"] = str(client_order_id)

        return self._request("POST", "/v2/orders", payload=payload, authenticated=True)

    def place_take_profit(
        self,
        symbol: str,
        size: int,
        side: str,
        take_profit_price: float,
        client_order_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Place a dedicated reduce-only take-profit limit order to lock in target gains.
        """
        pid = self.get_product_id(symbol)
        if not pid:
            return {"success": False, "error": f"Product not found for symbol {symbol}"}

        tp_side = "sell" if side.lower() == "buy" else "buy"
        tp_tick = self.round_to_tick(symbol, take_profit_price)
        payload = {
            "product_id": pid,
            "size": int(size),
            "side": tp_side,
            "order_type": "limit_order",
            "limit_price": str(tp_tick),
            "time_in_force": "gtc",
            "reduce_only": True
        }
        if client_order_id:
            payload["client_order_id"] = str(client_order_id)

        return self._request("POST", "/v2/orders", payload=payload, authenticated=True)

    def edit_order(
        self,
        order_id: int,
        product_id: Optional[int] = None,
        symbol: Optional[str] = None,
        stop_price: Optional[float] = None,
        limit_price: Optional[float] = None,
        size: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Edit an open order or bracket order on Delta Exchange.
        Endpoint: PUT /v2/orders
        """
        pid = product_id
        if pid is None and symbol:
            pid = self.get_product_id(symbol)

        if not pid:
            return {"success": False, "error": "product_id or valid symbol is required"}

        payload: Dict[str, Any] = {
            "id": int(order_id),
            "product_id": int(pid),
        }
        if stop_price is not None:
            payload["stop_price"] = str(stop_price)
        if limit_price is not None:
            payload["limit_price"] = str(limit_price)
        if size is not None:
            payload["size"] = int(size)

        return self._request("PUT", "/v2/orders", payload=payload, authenticated=True)

    def cancel_order(self, symbol: Any, order_id: int) -> Dict[str, Any]:
        """Cancel an open order by ID. Accepts either symbol string or integer product_id."""
        if isinstance(symbol, int):
            pid = symbol
        else:
            pid = self.get_product_id(str(symbol))
        if not pid:
            return {"success": False, "error": f"Product not found for symbol {symbol}"}

        payload = {
            "id": int(order_id),
            "product_id": pid
        }
        return self._request("DELETE", "/v2/orders", payload=payload, authenticated=True)

    def cancel_all_orders(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        """Cancel all open orders, optionally filtered by symbol."""
        payload: Dict[str, Any] = {}
        if symbol:
            pid = self.get_product_id(symbol)
            if pid:
                payload["product_id"] = pid
        return self._request("DELETE", "/v2/orders/all", payload=payload, authenticated=True)

    def close_position(self, symbol: str) -> Dict[str, Any]:
        """
        Close an active position using an offsetting reduce-only market order.
        Inspects active position size and executes opposite side to guarantee flat closure.
        """
        pos_res = self.get_positions()
        if not pos_res.get("success"):
            return {"success": False, "error": f"Failed to retrieve positions: {pos_res.get('error')}"}

        matching = [
            p for p in pos_res.get("result", [])
            if self.resolve_symbol(p.get("symbol") or p.get("product_symbol") or "") == self.resolve_symbol(symbol)
            and abs(float(p.get("size", 0))) > 0
        ]

        if not matching:
            return {"success": True, "message": f"No open position found for {symbol}"}

        target_pos = matching[0]
        pos_size = float(target_pos.get("size", 0))
        contracts = int(abs(pos_size))
        exit_side = "sell" if pos_size > 0 else "buy"

        return self.place_order(
            symbol=symbol,
            size=contracts,
            side=exit_side,
            order_type="market_order",
            reduce_only=True
        )
