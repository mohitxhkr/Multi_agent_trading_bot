"""Shared Telegram HTTP handling for the scanner and the command listener."""

import logging
import threading
import time

import requests


logger = logging.getLogger("telegram-transport")
_local = threading.local()
_lock = threading.Lock()
_status = {}


def telegram_health():
    """Only expose method names, counters, timestamps and fixed error categories."""
    with _lock:
        return {method: values.copy() for method, values in _status.items()}


def _record(method, error):
    now = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    with _lock:
        state = _status.setdefault(method, {"successes": 0, "failures": 0, "consecutive_failures": 0})
        state["last_attempt"] = now
        state["last_error"] = error
        if error:
            state["failures"] += 1
            state["consecutive_failures"] += 1
            failures = state["consecutive_failures"]
            if failures == 1 or failures % 10 == 0:
                logger.warning("Telegram %s failed (%s), consecutive failures=%d", method, error, failures)
        else:
            if state["consecutive_failures"]:
                logger.info("Telegram %s recovered", method)
            state["last_success"] = now
            state["successes"] += 1
            state["consecutive_failures"] = 0


def telegram_request(url, **kwargs):
    """Return a Bot API result. Never log URLs, tokens, chat IDs or raw exceptions."""
    method = url.rsplit("/", 1)[-1]
    if method not in {"getMe", "getUpdates", "sendMessage", "sendPhoto", "editMessageText", "answerCallbackQuery"}:
        raise ValueError("Unsupported Telegram method")
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
    read = method in {"getMe", "getUpdates"}
    request = _local.session.get if read else _local.session.post
    # The gateway may take ~16 seconds to return a structured 502 response.
    timeout = (5, 25 if method == "sendPhoto" else 20)
    # Capture the position before requests consumes a multipart stream.
    streams = [part[1] for part in kwargs.get("files", {}).values() if hasattr(part[1], "tell")]
    offsets = [(stream, stream.tell()) for stream in streams]
    for attempt in range(2):
        data = {}
        delay = None
        try:
            response = request(url, timeout=timeout, allow_redirects=False, **kwargs)
            try:
                body = response.json()
                if isinstance(body, dict):
                    data = body
            except ValueError:
                pass
            if data.get("ok") is True:
                _record(method, None)
                return data
            code = data.get("error_code") or response.status_code
            error = f"http_{code}" if isinstance(code, int) and 400 <= code <= 599 else "invalid_response"
            if code == 429:
                params = data.get("parameters")
                wait = params.get("retry_after", 1) if isinstance(params, dict) else 1
                if isinstance(wait, int) and 0 < wait <= 5:
                    delay = wait
        except requests.ConnectTimeout:
            error, delay = "connect_timeout", 1
        except requests.ReadTimeout:
            # A send may already have arrived. Do not replay a trade card or alert.
            error = "read_timeout"
        except requests.RequestException:
            error = "network_error"
        if delay is None or attempt:
            _record(method, error)
            return {**data, "ok": False, "description": data.get("description") or error}
        time.sleep(delay)
        for stream, offset in offsets:
            stream.seek(offset)
