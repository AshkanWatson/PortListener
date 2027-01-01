"""Notification provider interface and event formatting."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum


class NotificationKind(str, Enum):
    FAILURE = "failure"
    RECOVERY_STARTED = "recovery_started"
    RECOVERY_SUCCESS = "recovery_success"
    RECOVERY_FAILED = "recovery_failed"
    REBOOT = "reboot"


@dataclass(slots=True)
class NotificationEvent:
    kind: NotificationKind
    target: str
    host: str
    port: int
    state: str = ""
    consecutive_failures: int = 0
    downtime_seconds: float = 0.0
    recovery_action: str = ""
    detail: str = ""


def sanitize_notification_text(text: str) -> str:
    """Strip control characters and bound notification content."""
    return "".join(ch if ch.isprintable() or ch == " " else "?" for ch in text).strip()[:600]


def format_message(event: NotificationEvent) -> str:
    """Render a human-readable alert message shared by all providers."""
    labels = {
        NotificationKind.FAILURE: "Connection Failure",
        NotificationKind.RECOVERY_STARTED: "Recovery Started",
        NotificationKind.RECOVERY_SUCCESS: "Recovery Successful",
        NotificationKind.RECOVERY_FAILED: "Recovery Failed",
        NotificationKind.REBOOT: "Server Reboot Requested",
    }
    lines = [
        "PortListener Alert",
        "",
        f"Event: {labels[event.kind]}",
        f"Target: {sanitize_notification_text(event.target)}",
        f"Host: {sanitize_notification_text(event.host)}:{event.port}",
    ]
    if event.state:
        lines.append(f"Status: {sanitize_notification_text(event.state)}")
    if event.consecutive_failures:
        lines.append(f"Consecutive failures: {event.consecutive_failures}")
    if event.downtime_seconds > 0:
        lines.append(f"Downtime: {int(event.downtime_seconds)} seconds")
    if event.recovery_action:
        lines.append(f"Recovery: {sanitize_notification_text(event.recovery_action)}")
    if event.detail:
        lines.append(f"Detail: {sanitize_notification_text(event.detail)}")
    return "\n".join(lines)


class NotificationProvider(ABC):
    """Base class for pluggable notification backends."""

    name: str = "provider"

    @abstractmethod
    async def send(self, event: NotificationEvent) -> bool:
        """Deliver a notification; return True on success, never raise."""


Clock = Callable[[], float]
