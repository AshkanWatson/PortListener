"""Non-blocking notification dispatcher with cooldowns."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable

from ..config import Config
from ..logging_config import sanitize_log_text
from .base import NotificationEvent, NotificationProvider
from .telegram import TelegramNotifier


class NotificationManager:
    """Dispatches events to providers in tracked background tasks."""

    def __init__(
        self,
        config: Config,
        providers: Iterable[NotificationProvider] | None = None,
        *,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.logger = logger or logging.getLogger("portlistener.notifications")
        self.clock = clock
        self.tasks: set[asyncio.Task[bool]] = set()
        self._last_sent: dict[tuple[str, str], float] = {}
        if providers is None:
            providers = []
            if config.notifications.telegram.enabled:
                providers.append(
                    TelegramNotifier(
                        config.notifications.telegram,
                        logger=logging.getLogger("portlistener.notifications.telegram"),
                    )
                )
        self.providers: list[NotificationProvider] = list(providers)

    async def notify(self, event: NotificationEvent, *, force: bool = False) -> bool:
        """Queue a notification unless suppressed by the per-target cooldown."""
        if not self.providers:
            return False
        cooldown = self.config.notifications.cooldown
        key = (event.target, event.kind.value)
        now = self.clock()
        last = self._last_sent.get(key)
        if not force and cooldown > 0 and last is not None and now - last < cooldown:
            self.logger.debug(
                "Notification suppressed for %s (%s): cooldown active", event.target, event.kind.value
            )
            return False
        if not force:
            self._last_sent[key] = now
        task = asyncio.create_task(self._dispatch(event))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return True

    async def _dispatch(self, event: NotificationEvent) -> bool:
        delivered = False
        for provider in self.providers:
            try:
                if await provider.send(event):
                    delivered = True
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive isolation
                self.logger.error(
                    "Notification provider %s raised %s for %s",
                    provider.name,
                    sanitize_log_text(type(exc).__name__),
                    event.target,
                )
        return delivered

    async def close(self, timeout: float = 5.0) -> None:
        """Wait for in-flight notifications, then cancel stragglers."""
        if not self.tasks:
            return
        pending = list(self.tasks)
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
        except TimeoutError:
            self.logger.warning("Timed out waiting for pending notifications")
        for task in pending:
            if not task.done():
                task.cancel()
