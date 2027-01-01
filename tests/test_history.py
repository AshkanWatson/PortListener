"""SQLite monitoring history tests."""

from __future__ import annotations

import time
from pathlib import Path

from portlistener.health_checks import CheckResult, ErrorCategory
from portlistener.history import HistoryStore
from portlistener.recovery import RecoveryResult
from portlistener.state import TargetState


def test_history_records_and_queries(tmp_path: Path) -> None:
    db = tmp_path / "history.sqlite3"
    state = TargetState(name="VPN", last_check=time.time(), last_success=time.time())
    ok = CheckResult("VPN", True, 3.2, time.time())
    fail = CheckResult.failure("VPN", 1.1, time.time(), ErrorCategory.TIMEOUT, "timed out")
    recovery = RecoveryResult(
        target="VPN",
        action="systemd restart nginx.service",
        success=True,
        dry_run=False,
        started_at=time.time(),
        finished_at=time.time(),
        returncode=0,
    )
    with HistoryStore(db, enabled=True, retention_days=30) as store:
        store.record_check(ok, state)
        store.record_check(fail, state)
        store.record_recovery(recovery)
        store.record_event("VPN", "state_changed", "HEALTHY -> UNAVAILABLE")
        assert len(store.get_checks()) == 2
        assert len(store.get_checks("VPN")) == 2
        assert store.get_checks("Other") == []
        assert len(store.get_recoveries()) == 1
        assert len(store.get_events()) == 1
        snapshots = store.get_snapshots()
        assert len(snapshots) == 1
        assert snapshots[0]["target"] == "VPN"


def test_history_disabled_is_noop(tmp_path: Path) -> None:
    db = tmp_path / "history.sqlite3"
    store = HistoryStore(db, enabled=False)
    with store:
        store.record_check(
            CheckResult("T", True, 1.0, time.time()), TargetState(name="T")
        )
    assert not db.exists()
    assert store.get_checks() == []


def test_history_retention_prunes_old_records(tmp_path: Path) -> None:
    db = tmp_path / "history.sqlite3"
    now = [time.time()]
    store = HistoryStore(db, enabled=True, retention_days=1, clock=lambda: now[0])
    with store:
        state = TargetState(name="T")
        store.record_check(CheckResult("T", True, 1.0, now[0] - 10 * 86400), state)
        now[0] += 4000  # force prune on next check
        store.record_check(CheckResult("T", True, 1.0, now[0]), state)
        rows = store.get_checks()
        assert len(rows) == 1
        assert rows[0]["timestamp"] > now[0] - 100
