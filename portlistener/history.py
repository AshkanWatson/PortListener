"""Optional SQLite monitoring history and live state snapshots."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from .health_checks import CheckResult
from .recovery import RecoveryResult
from .state import TargetState

SCHEMA = """
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,
    target TEXT NOT NULL,
    ok INTEGER NOT NULL,
    state TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    error_kind TEXT NOT NULL,
    error_message TEXT NOT NULL,
    http_status INTEGER
);
CREATE INDEX IF NOT EXISTS idx_checks_target_time ON checks (target, timestamp DESC);

CREATE TABLE IF NOT EXISTS recoveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,
    target TEXT NOT NULL,
    action TEXT NOT NULL,
    success INTEGER NOT NULL,
    dry_run INTEGER NOT NULL,
    returncode INTEGER,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recoveries_target_time ON recoveries (target, timestamp DESC);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,
    target TEXT NOT NULL,
    event_type TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS state_snapshots (
    target TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    state TEXT NOT NULL,
    consecutive_failures INTEGER NOT NULL,
    last_success REAL,
    last_failure REAL,
    last_check REAL,
    last_error TEXT,
    last_recovery_attempt REAL,
    last_recovery_result TEXT,
    last_recovery_action TEXT
);
"""


class HistoryStore:
    """Thread-safe-by-connection SQLite store for checks, events, and snapshots."""

    def __init__(
        self,
        path: Path | str,
        *,
        enabled: bool = True,
        retention_days: int = 30,
        logger: logging.Logger | None = None,
        clock: Any = time.time,
    ) -> None:
        self.path = Path(path)
        self.enabled = enabled
        self.retention_days = retention_days
        self.logger = logger or logging.getLogger("portlistener.history")
        self.clock = clock
        self._connection: sqlite3.Connection | None = None
        self._last_prune: float = 0.0

    def open(self) -> None:
        if not self.enabled or self._connection is not None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
            if os.name == "posix":
                try:
                    # Group-restricted directory shared with the service group.
                    os.chmod(self.path.parent, 0o750)  # nosec B103
                except OSError:
                    pass
            connection = sqlite3.connect(str(self.path), timeout=5.0)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.executescript(SCHEMA)
            if os.name == "posix":
                try:
                    os.chmod(self.path, 0o640)
                except OSError:
                    pass
            self._connection = connection
        except (sqlite3.Error, OSError) as exc:
            self.logger.error(
                "Cannot initialize history database %s: %s", self.path, exc
            )
            self.enabled = False

    def close(self) -> None:
        if self._connection is not None:
            try:
                self._connection.commit()
                self._connection.close()
            except sqlite3.Error as exc:
                self.logger.error("Error closing history database: %s", exc)
            self._connection = None

    def __enter__(self) -> HistoryStore:
        self.open()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _execute(self, sql: str, params: tuple[Any, ...]) -> None:
        if not self.enabled:
            return
        if self._connection is None:
            self.open()
        if self._connection is None:
            return
        try:
            self._connection.execute(sql, params)
            self._connection.commit()
        except sqlite3.Error as exc:
            self.logger.error("History write failed: %s", exc)

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if not self.enabled or self._connection is None:
            return []
        try:
            cursor = self._connection.execute(sql, params)
            columns = [col[0] for col in cursor.description or []]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
        except sqlite3.Error as exc:
            self.logger.error("History read failed: %s", exc)
            return []

    def record_check(self, result: CheckResult, state: TargetState) -> None:
        self._execute(
            "INSERT INTO checks "
            "(timestamp, target, ok, state, latency_ms, error_kind, error_message, http_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                result.checked_at,
                result.target,
                int(result.ok),
                state.state.value,
                result.latency_ms,
                result.error_kind.value,
                result.error_message[:512],
                result.http_status,
            ),
        )
        self.update_snapshot(state)
        self._maybe_prune()

    def record_recovery(self, result: RecoveryResult) -> None:
        self._execute(
            "INSERT INTO recoveries "
            "(timestamp, target, action, success, dry_run, returncode, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                result.finished_at,
                result.target,
                result.action[:256],
                int(result.success),
                int(result.dry_run),
                result.returncode,
                (result.reason or result.stderr)[:512],
            ),
        )

    def record_event(self, target: str, event_type: str, detail: str) -> None:
        self._execute(
            "INSERT INTO events (timestamp, target, event_type, detail) VALUES (?, ?, ?, ?)",
            (self.clock(), target, event_type[:64], detail[:512]),
        )

    def update_snapshot(self, state: TargetState) -> None:
        self._execute(
            "INSERT INTO state_snapshots "
            "(target, timestamp, state, consecutive_failures, last_success, last_failure, "
            "last_check, last_error, last_recovery_attempt, last_recovery_result, last_recovery_action) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(target) DO UPDATE SET "
            "timestamp=excluded.timestamp, state=excluded.state, "
            "consecutive_failures=excluded.consecutive_failures, "
            "last_success=excluded.last_success, last_failure=excluded.last_failure, "
            "last_check=excluded.last_check, last_error=excluded.last_error, "
            "last_recovery_attempt=excluded.last_recovery_attempt, "
            "last_recovery_result=excluded.last_recovery_result, "
            "last_recovery_action=excluded.last_recovery_action",
            (
                state.name,
                self.clock(),
                state.state.value,
                state.consecutive_failures,
                state.last_success,
                state.last_failure,
                state.last_check,
                state.last_error[:512],
                state.last_recovery_attempt,
                state.last_recovery_result,
                state.last_recovery_action[:256],
            ),
        )

    def _maybe_prune(self) -> None:
        now = self.clock()
        if now - self._last_prune < 3600:
            return
        self._last_prune = now
        cutoff = now - self.retention_days * 86400
        self._execute("DELETE FROM checks WHERE timestamp < ?", (cutoff,))
        self._execute("DELETE FROM recoveries WHERE timestamp < ?", (cutoff,))
        self._execute("DELETE FROM events WHERE timestamp < ?", (cutoff,))

    def get_checks(self, target: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if target:
            return self._query(
                "SELECT * FROM checks WHERE target = ? ORDER BY id DESC LIMIT ?",
                (target, limit),
            )
        return self._query("SELECT * FROM checks ORDER BY id DESC LIMIT ?", (limit,))

    def get_recoveries(self, target: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if target:
            return self._query(
                "SELECT * FROM recoveries WHERE target = ? ORDER BY id DESC LIMIT ?",
                (target, limit),
            )
        return self._query("SELECT * FROM recoveries ORDER BY id DESC LIMIT ?", (limit,))

    def get_events(self, target: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if target:
            return self._query(
                "SELECT * FROM events WHERE target = ? ORDER BY id DESC LIMIT ?",
                (target, limit),
            )
        return self._query("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))

    def get_snapshots(self) -> list[dict[str, Any]]:
        return self._query("SELECT * FROM state_snapshots ORDER BY target")
