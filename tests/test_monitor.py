"""Monitoring engine, failure detection, state transitions, and lifecycle tests."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from portlistener.config import load_config
from portlistener.health_checks import CheckResult, ErrorCategory
from portlistener.monitor import MonitorEngine, run_one_shot_checks
from portlistener.notifications import NotificationManager
from portlistener.recovery import CommandResult, RecoveryEngine
from portlistener.state import HealthState, StateRegistry
from tests.conftest import FakeExecutor, base_config_dict, write_yaml


def _ok(name: str) -> CheckResult:
    return CheckResult(target=name, ok=True, latency_ms=1.0, checked_at=time.time())


def _fail(name: str, kind: ErrorCategory = ErrorCategory.REFUSED) -> CheckResult:
    return CheckResult.failure(name, 1.0, time.time(), kind, "connection refused")


def _cfg(tmp_path: Path, threshold: int = 3, cooldown: float = 10.0, extra_targets=None):
    data = base_config_dict()
    data["monitoring"]["failure_threshold"] = threshold
    data["monitoring"]["recovery_cooldown"] = cooldown
    data["recovery"]["cooldown"] = cooldown
    data["targets"][0]["recovery"] = {"strategy": "systemd", "service": "nginx"}
    if extra_targets:
        data["targets"].extend(extra_targets)
    return load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)


def test_single_failure_is_degraded_and_does_not_trigger_recovery(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    registry = StateRegistry(cfg, clock=lambda: 1000.0)
    target = cfg.targets[0]
    events = registry.record_check(target, _fail(target.name))
    state = registry.get(target.name)
    assert state.state == HealthState.DEGRADED
    assert state.consecutive_failures == 1
    assert state.downtime_seconds(1000.0) == 0.0
    assert [e.kind for e in events] == ["state_changed"]
    assert events[0].current == HealthState.DEGRADED


def test_consecutive_failures_reach_unavailable_and_trigger_recovery(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, threshold=3)
    registry = StateRegistry(cfg, clock=lambda: 1000.0)
    target = cfg.targets[0]
    events = []
    for i in range(3):
        events.extend(registry.record_check(target, _fail(target.name)))
    state = registry.get(target.name)
    assert state.state == HealthState.UNAVAILABLE
    assert state.consecutive_failures == 3
    assert state.downtime_start == 1000.0
    kinds = [e.kind for e in events]
    assert "state_changed" in kinds
    assert kinds[-1] == "recovery_required"


def test_recovery_cooldown_suppresses_repeated_triggers(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, threshold=1, cooldown=300.0)
    now = [1000.0]
    registry = StateRegistry(cfg, clock=lambda: now[0])
    target = cfg.targets[0]
    assert any(e.kind == "recovery_required" for e in registry.record_check(target, _fail(target.name)))
    registry.begin_recovery(target.name, "systemd restart nginx.service")
    registry.finish_recovery(target.name, False, "systemd restart nginx.service", "failed")
    now[0] += 10.0
    assert not any(e.kind == "recovery_required" for e in registry.record_check(target, _fail(target.name)))
    now[0] += 400.0
    assert any(e.kind == "recovery_required" for e in registry.record_check(target, _fail(target.name)))


def test_success_resets_failures_and_transitions_through_recovered(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, threshold=2)
    registry = StateRegistry(cfg, clock=lambda: 1000.0)
    target = cfg.targets[0]
    registry.record_check(target, _fail(target.name))
    registry.record_check(target, _fail(target.name))
    assert registry.get(target.name).state == HealthState.UNAVAILABLE
    events = registry.record_check(target, _ok(target.name))
    state = registry.get(target.name)
    assert state.state == HealthState.RECOVERED
    assert state.consecutive_failures == 0
    assert state.last_success == 1000.0
    assert state.downtime_seconds(1000.0) == 0.0
    assert events[0].current == HealthState.RECOVERED
    events = registry.record_check(target, _ok(target.name))
    assert state.state == HealthState.HEALTHY
    assert events[0].current == HealthState.HEALTHY


def test_transient_vs_persistent_error_classification(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    registry = StateRegistry(cfg, clock=lambda: 1000.0)
    target = cfg.targets[0]
    registry.record_check(target, _fail(target.name, ErrorCategory.TIMEOUT))
    state = registry.get(target.name)
    assert state.consecutive_transient_failures == 1
    assert state.last_error_kind.is_transient is True
    registry.record_check(target, _fail(target.name, ErrorCategory.HTTP_STATUS))
    assert state.consecutive_transient_failures == 0


async def test_end_to_end_recovery_after_consecutive_failures(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, threshold=2)
    cfg.monitoring.interval = 0.05
    cfg.history.enabled = True
    cfg.history.path = tmp_path / "history.sqlite3"
    fake = FakeExecutor()
    fake.results = [CommandResult(0, "active")] * 10
    results = [_fail("Local TCP"), _fail("Local TCP"), _ok("Local TCP")]
    index = [0]

    async def scripted_check(target):
        item = results[min(index[0], len(results) - 1)]
        index[0] += 1
        return item

    engine = MonitorEngine(
        cfg,
        check_fn=scripted_check,
        recovery=RecoveryEngine(cfg, executor=fake, clock=lambda: 1000.0),
        notifier=NotificationManager(cfg),
    )

    async def stop_after_recovery():
        while not fake.calls:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)
        engine.stop_event.set()

    runner = asyncio.create_task(engine.run())
    stopper = asyncio.create_task(stop_after_recovery())
    await asyncio.wait_for(asyncio.gather(runner, stopper), timeout=5.0)
    assert fake.calls[0][0] == ("/usr/bin/systemctl", "restart", "nginx.service")
    with engine.history:
        checks = engine.history.get_checks()
        recoveries = engine.history.get_recoveries()
    assert len(checks) >= 3
    assert len(recoveries) >= 1
    assert recoveries[0]["success"] == 1


async def test_no_overlapping_checks_per_target(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.monitoring.interval = 1
    active = [0]
    max_active = [0]

    async def slow_check(target):
        active[0] += 1
        max_active[0] = max(max_active[0], active[0])
        await asyncio.sleep(0.05)
        active[0] -= 1
        return _ok(target.name)

    engine = MonitorEngine(cfg, check_fn=slow_check)

    async def stop_soon():
        await asyncio.sleep(0.35)
        engine.stop_event.set()

    await asyncio.wait_for(
        asyncio.gather(engine.run(), stop_soon()),
        timeout=5.0,
    )
    assert max_active[0] == 1


async def test_multiple_targets_monitored_concurrently(tmp_path: Path) -> None:
    extra = [
        {"name": "Second", "host": "127.0.0.1", "port": 8080, "protocol": "tcp"},
        {"name": "Third", "host": "127.0.0.1", "port": 9090, "protocol": "tcp"},
    ]
    cfg = _cfg(tmp_path, extra_targets=extra)
    cfg.monitoring.interval = 1
    results = await run_one_shot_checks(cfg, check_fn=lambda t: asyncio.sleep(0, result=_ok(t.name)))
    assert len(results) == 3
    assert all(r.ok for r in results)

    seen: set[str] = set()
    started = asyncio.Event()

    async def tracking_check(target):
        seen.add(target.name)
        if len(seen) == 3:
            started.set()
        await started.wait()
        return _ok(target.name)

    engine = MonitorEngine(cfg, check_fn=tracking_check)

    async def stop_when_seen():
        await asyncio.wait_for(started.wait(), timeout=2.0)
        engine.stop_event.set()

    await asyncio.wait_for(asyncio.gather(engine.run(), stop_when_seen()), timeout=5.0)
    assert seen == {"Local TCP", "Second", "Third"}


async def test_exception_in_one_target_does_not_stop_others(tmp_path: Path) -> None:
    extra = [{"name": "Second", "host": "127.0.0.1", "port": 8080, "protocol": "tcp"}]
    cfg = _cfg(tmp_path, extra_targets=extra)
    cfg.monitoring.interval = 1
    checks = {"Local TCP": 0, "Second": 0}

    async def broken_check(target):
        checks[target.name] += 1
        if target.name == "Local TCP":
            raise RuntimeError("simulated bug")
        return _ok(target.name)

    engine = MonitorEngine(cfg, check_fn=broken_check)

    async def stop_soon():
        await asyncio.sleep(0.15)
        engine.stop_event.set()

    await asyncio.wait_for(asyncio.gather(engine.run(), stop_soon()), timeout=5.0)
    assert checks["Local TCP"] >= 1
    assert checks["Second"] >= 1


async def test_graceful_shutdown(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cfg.monitoring.interval = 0.1
    engine = MonitorEngine(cfg, check_fn=lambda t: asyncio.sleep(0, result=_ok(t.name)))
    task = asyncio.create_task(engine.run())
    await asyncio.sleep(0.05)
    engine.stop_event.set()
    await asyncio.wait_for(task, timeout=3.0)
    assert task.done()
    assert not engine._tasks


async def test_dry_run_monitor_does_not_execute_recovery(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, threshold=1)
    fake = FakeExecutor()
    engine = MonitorEngine(
        cfg,
        check_fn=lambda t: asyncio.sleep(0, result=_fail(t.name)),
        recovery=RecoveryEngine(cfg, executor=fake, dry_run=True),
        dry_run=True,
    )

    async def stop_when_snapshot():
        while engine.registry.get("Local TCP").last_recovery_result != "success":
            await asyncio.sleep(0.01)
        engine.stop_event.set()

    await asyncio.wait_for(asyncio.gather(engine.run(), stop_when_snapshot()), timeout=5.0)
    assert fake.calls == []
    assert engine.registry.get("Local TCP").last_recovery_action.startswith("DRY-RUN")
