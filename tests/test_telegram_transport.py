from unittest.mock import Mock, patch

import pytest
import requests
import server

from multiagent_team.orchestrator import MultiAgentTradingOrchestrator
from src import telegram_transport as transport
from src.telegram_bot import TelegramConfirmationBot
from src.telegram_notifier import TelegramNotifier


@pytest.fixture
def session(monkeypatch):
    client = Mock()
    monkeypatch.setattr(transport._local, "session", client, raising=False)
    monkeypatch.setattr(transport, "_status", {})
    return client


def response(**payload):
    result = Mock()
    result.json.return_value = payload
    return result


def test_read_timeout_is_unconfirmed_and_does_not_duplicate_card(session, caplog):
    bot = TelegramConfirmationBot("test_token", "123")
    bot.format_trade_proposal_card = Mock(return_value="Approval")
    session.post.side_effect = requests.ReadTimeout("URL contains sensitive-token")
    trade = {"symbol": "BTCUSD", "side": "buy"}
    assert not bot.request_trade_confirmation(trade, client=Mock(spec=[]))
    assert trade["telegram_delivery_failed"]
    assert not bot._active_trade_confirmations
    assert session.post.call_count == 1
    state = transport.telegram_health()
    assert state["sendMessage"]["last_error"] == "read_timeout"
    assert "sensitive-token" not in caplog.text + str(state)


@pytest.mark.parametrize("failure, delay", [
    (requests.ConnectTimeout(), 1),
    (response(ok=False, error_code=429, parameters={"retry_after": 2}), 2),
])
def test_retry_when_request_never_connected_or_telegram_refused(session, failure, delay):
    notifier = TelegramNotifier("test_token", "123")
    session.post.side_effect = [failure, response(ok=True, result={"message_id": 12})]
    with patch("time.sleep") as sleep:
        assert notifier.broadcast_message("test") == 1
    sleep.assert_called_once_with(delay)
    assert session.post.call_count == 2


def test_poll_recovers_separately_from_send(session):
    session.get.side_effect = [response(ok=True, result=[]), requests.ReadTimeout(), response(ok=True, result=[])]
    bot = TelegramConfirmationBot("test_token", "123")
    bot.last_update_id = 22
    bot.process_incoming_commands()
    assert transport.telegram_health()["getUpdates"]["last_error"] == "read_timeout"
    bot.process_incoming_commands()
    assert session.get.call_args.kwargs["params"]["offset"] == 22
    assert transport.telegram_health()["getUpdates"]["consecutive_failures"] == 0
    session.post.return_value = response(ok=False, error_code=403)
    assert not bot.send_alert("test")
    assert session.post.call_count == 1
    assert transport.telegram_health()["sendMessage"]["last_error"] == "http_403"


def test_zero_recipients_leaves_levels_pending():
    bot = Mock()
    bot.telegram.broadcast_message.return_value = 0
    with patch("multiagent_team.orchestrator.os.path.exists", return_value=False), patch("builtins.open") as opened:
        assert not MultiAgentTradingOrchestrator.check_and_dispatch_daily_market_levels(bot, force=True)
    opened.assert_not_called()
    bot.telegram.broadcast_photo.assert_not_called()


def test_startup_waits_for_poll_recovery_without_resending(session):
    notifier = TelegramNotifier("test_token", "123")
    session.post.return_value = response(ok=True, result={"message_id": 123})
    transport._record("getUpdates", "http_502")

    def recover(_seconds):
        session.post.assert_not_called()
        transport._record("getUpdates", None)

    with patch.dict(server.scanner_status), patch("server.time.sleep", side_effect=recover):
        server._send_startup_when_available(notifier, "online")
        assert server.scanner_status["telegram_startup_ack"] is True
    session.post.assert_called_once()
