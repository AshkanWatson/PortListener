"""Logging setup with rotation, UTC timestamps, redaction, and injection safety."""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import Config

TELEGRAM_TOKEN_RE = re.compile(r"(?<![0-9])[0-9]{6,}:[A-Za-z0-9_-]{20,}")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_log_text(text: str) -> str:
    """Neutralize control characters to prevent forged log lines."""
    return CONTROL_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", text)


class RedactingFilter(logging.Filter):
    """Redacts known secrets and Telegram tokens from every log record."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for secret in self.secrets:
            if secret:
                message = message.replace(secret, "***REDACTED***")
        message = TELEGRAM_TOKEN_RE.sub("bot***:***", message)
        message = sanitize_log_text(message)
        record.msg = message
        record.args = ()
        return True


class UTCFormatter(logging.Formatter):
    """ISO-8601 UTC timestamps for consistent log correlation."""

    converter = __import__("time").gmtime

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        import datetime

        dt = datetime.datetime.fromtimestamp(record.created, tz=datetime.UTC)
        return dt.strftime(datefmt or "%Y-%m-%dT%H:%M:%SZ")


def setup_logging(config: Config, *, secrets: tuple[str, ...] = ()) -> logging.Logger:
    """Configure the root ``portlistener`` logger and return it."""
    logger = logging.getLogger("portlistener")
    logger.setLevel(getattr(logging, config.logging.level, logging.INFO))
    logger.propagate = False
    # Avoid duplicate handlers if setup_logging is called more than once.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    redactor = RedactingFilter(secrets)
    formatter = UTCFormatter(
        "%(asctime)s %(levelname)-8s [%(name)s] %(message)s"
    )

    if config.logging.console:
        console = logging.StreamHandler()
        console.setLevel(logging.DEBUG)
        console.setFormatter(formatter)
        console.addFilter(redactor)
        logger.addHandler(console)

    log_file: Path = config.logging.file
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        handler: RotatingFileHandler = RotatingFileHandler(
            log_file,
            maxBytes=config.logging.max_bytes,
            backupCount=config.logging.backup_count,
            encoding="utf-8",
        )
        if os.name == "posix":
            try:
                os.chmod(log_file, 0o640)
                # Group-restricted directory shared with the service group.
                os.chmod(log_file.parent, 0o750)  # nosec B103
            except OSError:
                pass
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(formatter)
        handler.addFilter(redactor)
        logger.addHandler(handler)
    except OSError as exc:
        logger.warning(
            "Cannot open log file %s (%s); continuing with console logging only",
            log_file,
            exc.strerror or type(exc).__name__,
        )
    return logger
