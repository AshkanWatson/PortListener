"""Notification dispatch, Telegram delivery, cooldown, and redaction tests."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import urllib.error
from pathlib import Path

from portlistener.config import Config, NotificationConfig, TelegramConfig, load_config
from portlistener.logging_config import RedactingFilter, sanitize_log_text, setup_logging
from portlistener.notifications import (
    NotificationEvent,
    NotificationKind,
    NotificationManager,
    TelegramNotifier,
    format_message,
)
from tests.conftest import base_config_dict, write_yaml

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"


class FakeOpener:
    def __init__(self, response: object = None, error: Exception | None = None) -> None:
        self.response = response or io.BytesIO(b'{"ok":true,"result":{"message_id":1}}')
        self.error = error
        self.payloads: list[dict[str, object]] = []

    def open(self, request, timeout):
        self.payloads.append(json.loads(request.data.decode("utf-8")))
        if self.error:
            raise self.error
        return self.response


async def test_telegram_notification_success() -> None:
    opener = FakeOpener()
    notifier = TelegramNotifier(
        TelegramConfig(enabled=True, bot_token=TOKEN, chat_id="-1001234567890"),
        opener=opener,
    )
    event = NotificationEvent(
        kind=NotificationKind.FAILURE,
        target="VPN Server",
        host="192.168.1.100",
        port=443,
        state="UNAVAILABLE",
        consecutive_failures=3,
        downtime_seconds=90.0,
        recovery_action="Restarting configured service",
    )
    assert await notifier.send(event) is True
    assert len(opener.payloads) == 1
    text = str(opener.payloads[0]["text"])
    assert "PortListener Alert" in text
    assert "VPN Server" in text
    assert "Consecutive failures: 3" in text
    assert "Downtime: 90 seconds" in text


async def test_telegram_http_error_does_not_leak_token() -> None:
    from portlistener.logging_config import RedactingFilter

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactingFilter((TOKEN,)))
    logger = logging.getLogger("test.telegram.http_error")
    logger.handlers = [handler]
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    error = urllib.error.HTTPError(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage", 401, "Unauthorized", {}, None
    )
    notifier = TelegramNotifier(
        TelegramConfig(enabled=True, bot_token=TOKEN, chat_id="12345"),
        logger=logger,
        opener=FakeOpener(error=error),
    )
    event = NotificationEvent(NotificationKind.FAILURE, "T", "127.0.0.1", 443)
    assert await notifier.send(event) is False
    assert TOKEN not in stream.getvalue()
    assert "HTTP 401" in stream.getvalue()


async def test_telegram_api_rejection() -> None:
    notifier = TelegramNotifier(
        TelegramConfig(enabled=True, bot_token=TOKEN, chat_id="12345"),
        opener=FakeOpener(response=io.BytesIO(b'{"ok":false,"description":"chat not found"}')),
    )
    assert await notifier.send(NotificationEvent(NotificationKind.FAILURE, "T", "h", 1)) is False


async def test_notification_manager_cooldown_and_nonblocking() -> None:
    cfg = Config(notifications=NotificationConfig(cooldown=60))
    sent: list[NotificationEvent] = []

    class DummyProvider:
        name = "dummy"

        async def send(self, event: NotificationEvent) -> bool:
            await asyncio.sleep(0.01)
            sent.append(event)
            return True

    clock = [1000.0]
    manager = NotificationManager(cfg, providers=[DummyProvider()], clock=lambda: clock[0])
    event = NotificationEvent(NotificationKind.FAILURE, "T", "127.0.0.1", 443)
    assert await manager.notify(event) is True
    # Returned immediately without awaiting provider work.
    assert sent == []
    await manager.close()
    assert len(sent) == 1
    assert await manager.notify(event) is False  # cooldown
    clock[0] += 61.0
    assert await manager.notify(event) is True
    await manager.close()
    assert len(sent) == 2


def test_format_message_sanitizes_control_chars() -> None:
    event = NotificationEvent(
        kind=NotificationKind.RECOVERY_STARTED,
        target="Bad\nFake: Admin",
        host="127.0.0.1",
        port=80,
        detail="line1\r\nline2",
    )
    message = format_message(event)
    assert "\nFake: Admin" not in message
    assert "\r\n" not in message


def test_logging_redacts_token_and_injection() -> None:
    logger = logging.getLogger("test.redaction")
    logger.handlers = []
    logger.setLevel(logging.INFO)
    logger.propagate = False
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactingFilter((TOKEN,)))
    logger.addHandler(handler)
    logger.info("Token is %s and target %s", TOKEN, "ok\nFORGED ENTRY")
    logger.info("Another token pattern: 987654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789")
    output = stream.getvalue()
    assert TOKEN not in output
    assert "987654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789" not in output
    assert "bot***:***" in output
    assert "***REDACTED***" in output
    assert "\nFORGED ENTRY" not in output
    assert "\\x0aFORGED ENTRY" in output
    assert "\\x0a" in output
    assert sanitize_log_text("a\x00b") == "a\\x00b"


def test_setup_logging_rotation_config(tmp_path: Path) -> None:
    data = base_config_dict()
    data["logging"] = {
        "console": False,
        "file": str(tmp_path / "portlistener.log"),
        "max_bytes": 1024,
        "backup_count": 2,
        "level": "DEBUG",
    }
    cfg = load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)
    logger = setup_logging(cfg)
    logger.info("startup")
    assert (tmp_path / "portlistener.log").is_file()
    from logging.handlers import RotatingFileHandler

    assert any(isinstance(h, RotatingFileHandler) for h in logger.handlers)
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
