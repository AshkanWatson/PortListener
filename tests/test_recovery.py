"""Recovery strategy, safety, dry-run, and command validation tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from portlistener.config import Config, load_config
from portlistener.recovery import (
    DirectExecutor,
    RecoveryEngine,
    SudoExecutor,
    validate_recovery_command,
)
from portlistener.state import StateRegistry
from tests.conftest import FakeExecutor, base_config_dict, write_yaml


def _reboot_ready_config(tmp_path: Path) -> Config:
    data = base_config_dict()
    data["recovery"]["reboot"] = {
        "enabled": True,
        "min_failures": 5,
        "min_recovery_attempts": 2,
        "cooldown": 60,
        "max_attempts": 1,
        "require_service_recovery": True,
    }
    data["targets"][0]["recovery"] = {"strategy": "systemd", "service": "nginx"}
    return load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)


def _advance_failures(registry: StateRegistry, cfg: Config, count: int, now: float) -> None:
    from portlistener.health_checks import CheckResult, ErrorCategory

    target = cfg.targets[0]
    for i in range(count):
        result = CheckResult.failure(
            target.name, 1.0, now + i, ErrorCategory.REFUSED, "connection refused"
        )
        registry.record_check(target, result)


async def test_systemd_restart_success_with_verification(
    tmp_path: Path, fake_executor: FakeExecutor
) -> None:
    cfg = make_config_for_systemd(tmp_path)
    registry = StateRegistry(cfg, clock=lambda: 1000.0)
    state = registry.states[cfg.targets[0].name]
    engine = RecoveryEngine(cfg, executor=fake_executor, clock=lambda: 1000.0)
    result = await engine.recover(cfg.targets[0], state)
    assert result.success is True
    assert fake_executor.calls[0][0] == ("/usr/bin/systemctl", "restart", "nginx.service")
    assert fake_executor.calls[1][0] == ("/usr/bin/systemctl", "is-active", "nginx.service")


def make_config_for_systemd(tmp_path: Path) -> Config:
    data = base_config_dict()
    data["targets"][0]["recovery"] = {"strategy": "systemd", "service": "nginx"}
    return load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)


async def test_systemd_restart_failure(tmp_path: Path) -> None:
    cfg = make_config_for_systemd(tmp_path)
    executor = FakeExecutor(
        [
            __import__("portlistener.recovery", fromlist=["CommandResult"]).CommandResult(
                returncode=1, stderr="Unit nginx.service not found"
            )
        ]
    )
    engine = RecoveryEngine(cfg, executor=executor, clock=lambda: 1000.0)
    result = await engine.recover(cfg.targets[0], StateRegistry(cfg).states[cfg.targets[0].name])
    assert result.success is False
    assert "code 1" in result.reason
    assert len(executor.calls) == 1


async def test_service_verification_failure(tmp_path: Path) -> None:
    cfg = make_config_for_systemd(tmp_path)
    CommandResult = __import__("portlistener.recovery", fromlist=["CommandResult"]).CommandResult
    executor = FakeExecutor([CommandResult(0, "restarted"), CommandResult(3, "inactive")])
    engine = RecoveryEngine(cfg, executor=executor, clock=lambda: 1000.0)
    result = await engine.recover(cfg.targets[0], StateRegistry(cfg).states[cfg.targets[0].name])
    assert result.success is False
    assert "verification failed" in result.reason


async def test_recovery_timeout(tmp_path: Path, fake_executor: FakeExecutor) -> None:
    CommandResult = __import__("portlistener.recovery", fromlist=["CommandResult"]).CommandResult
    fake_executor.results = CommandResult(124, timed_out=True, stderr="command timed out")
    cfg = make_config_for_systemd(tmp_path)
    engine = RecoveryEngine(cfg, executor=fake_executor, clock=lambda: 1000.0)
    result = await engine.recover(cfg.targets[0], StateRegistry(cfg).states[cfg.targets[0].name])
    assert result.success is False
    assert result.returncode == 124
    assert "timed out" in result.reason


async def test_dry_run_does_not_execute_anything(tmp_path: Path, fake_executor: FakeExecutor) -> None:
    cfg = make_config_for_systemd(tmp_path)
    engine = RecoveryEngine(cfg, executor=fake_executor, dry_run=True, clock=lambda: 1000.0)
    result = await engine.recover(cfg.targets[0], StateRegistry(cfg).states[cfg.targets[0].name])
    assert result.success is True
    assert result.dry_run is True
    assert "DRY-RUN" in result.action
    assert result.would_execute == ("/usr/bin/systemctl", "restart", "nginx.service")
    assert fake_executor.calls == []


def test_validate_recovery_command() -> None:
    allowed = ("/usr/bin/systemctl",)
    assert validate_recovery_command(["/usr/bin/systemctl", "restart", "nginx"], allowed) == (
        "/usr/bin/systemctl",
        "restart",
        "nginx",
    )
    for bad in [
        ("systemctl", "restart", "nginx"),
        ("/bin/sh", "-c", "reboot"),
        ("/usr/bin/systemctl", "restart\nrm -rf /"),
        (),
        ["/usr/bin/systemctl", "restart", "nginx; reboot"],
    ]:
        with pytest.raises(ValueError):
            validate_recovery_command(bad, allowed)


def test_reboot_disabled_by_default(tmp_path: Path) -> None:
    cfg = _reboot_ready_config(tmp_path)
    cfg.recovery.reboot.enabled = False
    engine = RecoveryEngine(cfg, is_local=lambda host: True)
    allowed, reason = engine.evaluate_reboot(cfg.targets[0], StateRegistry(cfg).states["Local TCP"])
    assert allowed is False
    assert "disabled" in reason


def test_reboot_never_triggered_for_remote_target(tmp_path: Path) -> None:
    cfg = _reboot_ready_config(tmp_path)
    engine = RecoveryEngine(cfg, is_local=lambda host: False)
    state = StateRegistry(cfg).states["Local TCP"]
    allowed, reason = engine.evaluate_reboot(cfg.targets[0], state)
    assert allowed is False
    assert "remote" in reason


def test_reboot_requires_service_recovery_attempts_and_failure(tmp_path: Path) -> None:
    cfg = _reboot_ready_config(tmp_path)
    engine = RecoveryEngine(cfg, is_local=lambda host: True)
    registry = StateRegistry(cfg, clock=lambda: 1000.0)
    state = registry.states["Local TCP"]
    assert engine.evaluate_reboot(cfg.targets[0], state)[0] is False
    _advance_failures(registry, cfg, 10, 1000.0)
    # Failures alone are insufficient: service recovery must have failed first.
    assert engine.evaluate_reboot(cfg.targets[0], state)[0] is False
    state.total_recovery_attempts = 3
    state.last_recovery_result = "success"
    assert engine.evaluate_reboot(cfg.targets[0], state)[0] is False
    state.last_recovery_result = "failed"
    assert engine.evaluate_reboot(cfg.targets[0], state)[0] is True


def test_reboot_cooldown_enforced(tmp_path: Path) -> None:
    cfg = _reboot_ready_config(tmp_path)
    now = [1000.0]
    clock = lambda: now[0]
    engine = RecoveryEngine(cfg, clock=clock, is_local=lambda host: True)
    registry = StateRegistry(cfg, clock=clock)
    state = registry.states["Local TCP"]
    _advance_failures(registry, cfg, 10, 1000.0)
    now[0] = 4950.0
    state.total_recovery_attempts = 3
    state.last_recovery_result = "failed"
    state.reboot_attempts = 0
    state.last_reboot_attempt = 4900.0
    assert engine.evaluate_reboot(cfg.targets[0], state)[0] is False
    now[0] = 4900.0 + cfg.recovery.reboot.cooldown + 1
    assert engine.evaluate_reboot(cfg.targets[0], state)[0] is True


async def test_reboot_escalation_after_failed_service_recovery(tmp_path: Path) -> None:
    CommandResult = __import__("portlistener.recovery", fromlist=["CommandResult"]).CommandResult
    cfg = _reboot_ready_config(tmp_path)
    executor = FakeExecutor(
        [
            CommandResult(1, stderr="service restart failed"),
            CommandResult(0, stdout="Rebooting"),
        ]
    )
    registry = StateRegistry(cfg, clock=lambda: 1000.0)
    state = registry.states["Local TCP"]
    _advance_failures(registry, cfg, 10, 1000.0)
    state.total_recovery_attempts = 3
    state.last_recovery_result = "failed"
    engine = RecoveryEngine(cfg, executor=executor, clock=lambda: 5000.0, is_local=lambda h: True)
    result = await engine.recover(cfg.targets[0], state)
    assert result.success is True
    assert result.action == "server reboot"
    assert executor.calls[-1][0] == ("/usr/bin/systemctl", "reboot")
    assert state.reboot_attempts == 1


def test_is_local_host_safeguards() -> None:
    from portlistener.recovery import is_local_host

    assert is_local_host("127.0.0.1") is True
    assert is_local_host("::1") is True
    assert is_local_host("localhost") is True
    assert is_local_host("8.8.8.8") is False
    assert is_local_host("example.com") is False


def test_direct_executor_refuses_non_root(tmp_path: Path) -> None:
    import asyncio
    import os

    executor = DirectExecutor(allow_root=True)
    if getattr(os, "geteuid", lambda: -1)() != 0:
        result = asyncio.run(executor.execute(("/usr/bin/systemctl", "reboot"), 5))
        assert result.returncode == 126


def test_sudo_executor_uses_argument_array(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    captured: list[tuple[str, ...]] = []

    async def fake_run(argv: tuple[str, ...], timeout: float):
        captured.append(argv)
        return __import__("portlistener.recovery", fromlist=["CommandResult"]).CommandResult(0, "active")

    monkeypatch.setattr("portlistener.recovery._run_subprocess", fake_run)
    result = asyncio.run(SudoExecutor("/usr/bin/sudo").execute(("/usr/bin/systemctl", "restart", "nginx"), 5))
    assert result.returncode == 0
    assert captured == [("/usr/bin/sudo", "-n", "/usr/bin/systemctl", "restart", "nginx")]
