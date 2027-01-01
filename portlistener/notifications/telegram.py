"""Telegram notification provider using stdlib urllib (no extra dependencies)."""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from typing import Any

from ..config import TelegramConfig
from ..logging_config import sanitize_log_text
from .base import NotificationEvent, NotificationProvider, format_message


class TelegramNotifier(NotificationProvider):
    """Sends alerts via the Telegram Bot API ``sendMessage`` method."""

    name = "telegram"

    def __init__(
        self,
        config: TelegramConfig,
        logger: logging.Logger | None = None,
        opener: Any = None,
    ) -> None:
        self.config = config
        self.logger = logger or logging.getLogger("portlistener.notifications.telegram")
        self._opener = opener or urllib.request.build_opener()
        self._url = f"{config.api_url}/bot{config.bot_token}/sendMessage"

    def _post(self, payload: bytes) -> dict[str, Any]:
        request = urllib.request.Request(
            self._url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with self._opener.open(request, timeout=self.config.timeout) as response:
            body = response.read(4096).decode("utf-8", errors="replace")
            return json.loads(body)

    async def send(self, event: NotificationEvent) -> bool:
        if not self.config.enabled or not self.config.bot_token or not self.config.chat_id:
            return False
        payload = json.dumps(
            {
                "chat_id": self.config.chat_id,
                "text": format_message(event),
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        try:
            result = await asyncio.to_thread(self._post, payload)
        except urllib.error.HTTPError as exc:
            # Never log the URL (it contains the bot token).
            self.logger.warning(
                "Telegram delivery failed for %s (HTTP %s)", event.target, exc.code
            )
            return False
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            self.logger.warning(
                "Telegram delivery failed for %s (%s)",
                event.target,
                sanitize_log_text(type(exc).__name__),
            )
            return False
        except Exception as exc:  # pragma: no cover - defensive isolation
            self.logger.warning(
                "Telegram delivery failed unexpectedly for %s (%s)",
                event.target,
                sanitize_log_text(type(exc).__name__),
            )
            return False
        if isinstance(result, dict) and result.get("ok"):
            self.logger.info("Telegram notification delivered for %s (%s)", event.target, event.kind.value)
            return True
        self.logger.warning(
            "Telegram API rejected notification for %s (%s)", event.target, event.kind.value
        )
        return False
