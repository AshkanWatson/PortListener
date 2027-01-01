"""Asynchronous multi-target monitoring engine."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace

from .config import Config, TargetConfig
from .health_checks import CheckResult, ErrorCategory, perform_check
from .history import HistoryStore
from .notifications import NotificationEvent, NotificationKind, NotificationManager
from .recovery import RecoveryEngine, RecoveryResult, sanitize_output
from .state import HealthState, StateEvent, StateRegistry, TargetState

CheckFunction = Callable[[TargetConfig], Awaitable[CheckResult]]


async def run_one_shot_checks(
    config: Config,
    check_fn: CheckFunction = perform_check,
) -> list[CheckResult]:
    """Run a single concurrent check of every enabled target (no state/recovery)."""

    async def safe_check(target: TargetConfig) -> CheckResult:
        try:
            return await asyncio.wait_for(
                check_fn(target),
                timeout=(target.timeout or config.monitoring.timeout) + 5.0,
            )
        except TimeoutError:
            return CheckResult.failure(
                target.name,
                0.0,
                time.time(),
                ErrorCategory.TIMEOUT,
                "check exceeded execution timeout",
            )
        except Exception as exc:  # pragma: no cover - defensive isolation
            return CheckResult.failure(
                target.name,
                0.0,
                time.time(),
                ErrorCategory.UNEXPECTED,
                f"{type(exc).__name__}: {exc}",
            )

    targets = [
        replace(t, timeout=t.timeout if t.timeout is not None else config.monitoring.timeout)
        for t in config.enabled_targets()
    ]
    return list(await asyncio.gather(*(safe_check(t) for t in targets)))


class MonitorEngine:
    """Owns one asyncio task per target and coordinates state, recovery, alerts, history."""

    def __init__(
        self,
        config: Config,
        *,
        registry: StateRegistry | None = None,
        recovery: RecoveryEngine | None = None,
        notifier: NotificationManager | None = None,
        history: HistoryStore | None = None,
        check_fn: CheckFunction = perform_check,
        dry_run: bool = False,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.logger = logger or logging.getLogger("portlistener.monitor")
        self.clock = clock
        self.dry_run = dry_run
        self.registry = registry or StateRegistry(config, clock=clock)
        self.recovery = recovery or RecoveryEngine(
            config, dry_run=dry_run, logger=logging.getLogger("portlistener.recovery"), clock=clock
        )
        self.notifier = notifier or NotificationManager(
            config, logger=logging.getLogger("portlistener.notifications"), clock=clock
        )
        self.history = history or HistoryStore(
            config.history.path,
            enabled=config.history.enabled,
            retention_days=config.history.retention_days,
        )
        self.check_fn = check_fn
        self.stop_event = asyncio.Event()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._locks: dict[str, asyncio.Lock] = {
            t.name: asyncio.Lock() for t in config.targets
        }
        self._original_handlers: dict[signal.Signals, object] = {}

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        if os.name == "posix":
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.add_signal_handler(sig, self.stop_event.set)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
        else:
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    self._original_handlers[sig] = signal.getsignal(sig)
                    signal.signal(
                        sig,
                        lambda _signum, _frame, _loop=loop: _loop.call_soon_threadsafe(
                            self.stop_event.set
                        ),
                    )
                except (ValueError, OSError):
                    pass

    def _restore_signal_handlers(self) -> None:
        if os.name == "posix":
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
        else:
            for sig, handler in self._original_handlers.items():
                try:
                    signal.signal(sig, handler)  # type: ignore[arg-type]
                except (ValueError, OSError):
                    pass
            self._original_handlers.clear()

    async def run(self) -> None:
        """Start all target tasks and block until SIGTERM/SIGINT or ``stop_event``."""
        self.history.open()
        self._install_signal_handlers()
        enabled = self.config.enabled_targets()
        self.logger.info(
            "PortListener started (dry_run=%s, targets=%d, interval=%gs, "
            "failure_threshold=%d, recovery_cooldown=%gs)",
            self.dry_run,
            len(enabled),
            self.config.monitoring.interval,
            self.config.monitoring.failure_threshold,
            self.config.monitoring.recovery_cooldown,
        )
        for target in enabled:
            task = asyncio.create_task(self._target_loop(target), name=f"target-{target.name}")
            self._tasks[target.name] = task
        try:
            await self.stop_event.wait()
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        """Cancel target tasks, drain notifications, and close resources."""
        self.stop_event.set()
        self.logger.info("PortListener shutting down")
        for task in self._tasks.values():
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        await self.notifier.close()
        self.history.close()
        self._restore_signal_handlers()
        self.logger.info("PortListener stopped")

    async def _safe_check(self, target: TargetConfig) -> CheckResult:
        try:
            return await asyncio.wait_for(
                self.check_fn(target),
                timeout=(target.timeout or self.config.monitoring.timeout) + 5.0,
            )
        except TimeoutError:
            return CheckResult.failure(
                target.name,
                0.0,
                self.clock(),
                ErrorCategory.TIMEOUT,
                "check exceeded execution timeout",
            )
        except Exception as exc:  # pragma: no cover - defensive isolation
            self.logger.exception("Unexpected check error for %s", target.name)
            return CheckResult.failure(
                target.name,
                0.0,
                self.clock(),
                ErrorCategory.UNEXPECTED,
                f"{type(exc).__name__}: {exc}",
            )

    async def _target_loop(self, target: TargetConfig) -> None:
        loop = asyncio.get_running_loop()
        interval = target.interval or self.config.monitoring.interval
        while not self.stop_event.is_set():
            started = loop.time()
            try:
                # One lock per target guarantees no overlapping checks or recoveries.
                async with self._locks[target.name]:
                    effective_target = replace(
                        target,
                        timeout=target.timeout if target.timeout is not None else self.config.monitoring.timeout,
                    )
                    result = await self._safe_check(effective_target)
                    self._log_check(target, result)
                    events = self.registry.record_check(target, result)
                    state = self.registry.get(target.name)
                    if state:
                        self.history.record_check(result, state)
                    await self._process_events(target, events, result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - isolate target failures
                self.logger.exception("Unexpected error in monitoring loop for %s", target.name)
                self.history.record_event(target.name, "loop_error", str(exc)[:512])
            delay = max(0.0, interval - (loop.time() - started))
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue

    def _log_check(self, target: TargetConfig, result: CheckResult) -> None:
        if result.ok:
            self.logger.info(
                "Check OK for %s (%s:%d, %.2fms)",
                target.name,
                target.host,
                target.port,
                result.latency_ms,
            )
        else:
            self.logger.warning(
                "Check FAILED for %s (%s:%d): %s (%s, %.2fms)",
                target.name,
                target.host,
                target.port,
                sanitize_output(result.error_message),
                result.error_kind.value,
                result.latency_ms,
            )

    async def _process_events(
        self, target: TargetConfig, events: list[StateEvent], result: CheckResult
    ) -> None:
        state = self.registry.get(target.name)
        if state is None:
            return
        for event in events:
            if event.kind == "state_changed":
                self.logger.info(
                    "State change for %s: %s -> %s (%s)",
                    event.target,
                    event.previous.value,
                    event.current.value,
                    sanitize_output(event.reason),
                )
                self.history.record_event(event.target, "state_changed", event.reason)
                if event.current == HealthState.UNAVAILABLE:
                    await self.notifier.notify(
                        NotificationEvent(
                            kind=NotificationKind.FAILURE,
                            target=target.name,
                            host=target.host,
                            port=target.port,
                            state=HealthState.UNAVAILABLE.value,
                            consecutive_failures=state.consecutive_failures,
                            downtime_seconds=state.downtime_seconds(self.clock()),
                            detail=f"{result.error_kind.value}: {result.error_message}",
                        )
                    )
            elif event.kind == "recovery_required":
                await self._attempt_recovery(target, state, result)

    async def _attempt_recovery(
        self, target: TargetConfig, state: TargetState, result: CheckResult
    ) -> None:
        action = self._describe_action(target)
        self.registry.begin_recovery(target.name, action)
        self.logger.info(
            "Recovery required for %s: %s (failures=%d, downtime=%.0fs, %s)",
            target.name,
            action,
            state.consecutive_failures,
            state.downtime_seconds(self.clock()),
            "dry-run" if self.dry_run else "live",
        )
        await self.notifier.notify(
            NotificationEvent(
                kind=NotificationKind.RECOVERY_STARTED,
                target=target.name,
                host=target.host,
                port=target.port,
                state=state.state.value,
                consecutive_failures=state.consecutive_failures,
                downtime_seconds=state.downtime_seconds(self.clock()),
                recovery_action=action,
            )
        )
        timeout = (target.recovery.timeout or self.config.recovery.command_timeout) + 15.0
        try:
            recovery_result = await asyncio.wait_for(
                self.recovery.recover(target, state), timeout=timeout
            )
        except TimeoutError:
            recovery_result = RecoveryResult(
                target=target.name,
                action=action,
                success=False,
                dry_run=self.dry_run,
                started_at=self.clock(),
                finished_at=self.clock(),
                reason="recovery engine timed out",
            )
        except Exception as exc:  # pragma: no cover - isolate recovery errors
            self.logger.exception("Unexpected recovery error for %s", target.name)
            recovery_result = RecoveryResult(
                target=target.name,
                action=action,
                success=False,
                dry_run=self.dry_run,
                started_at=self.clock(),
                finished_at=self.clock(),
                reason=f"unexpected error: {type(exc).__name__}",
            )
        transition = self.registry.finish_recovery(
            target.name,
            recovery_result.success,
            recovery_result.action,
            recovery_result.reason,
        )
        self.history.record_recovery(recovery_result)
        if transition:
            self.history.record_event(target.name, "state_changed", transition.reason)
        await self.notifier.notify(
            NotificationEvent(
                kind=(
                    NotificationKind.REBOOT
                    if recovery_result.action == "server reboot" and recovery_result.success
                    else NotificationKind.RECOVERY_SUCCESS
                    if recovery_result.success
                    else NotificationKind.RECOVERY_FAILED
                ),
                target=target.name,
                host=target.host,
                port=target.port,
                state=self.registry.get(target.name).state.value,  # type: ignore[union-attr]
                consecutive_failures=state.consecutive_failures,
                downtime_seconds=state.downtime_seconds(self.clock()),
                recovery_action=recovery_result.action,
                detail=recovery_result.reason,
            )
        )

    def _describe_action(self, target: TargetConfig) -> str:
        strategy = target.recovery.strategy
        if self.dry_run:
            prefix = "DRY-RUN: "
        else:
            prefix = ""
        if strategy == "systemd":
            unit = (
                target.recovery.service
                if "." in target.recovery.service
                else f"{target.recovery.service}.service"
            )
            return f"{prefix}systemd restart {unit}"
        if strategy == "command":
            return f"{prefix}custom command {target.recovery.command[0]}"
        if strategy == "reboot":
            return f"{prefix}server reboot"
        return f"{prefix}no configured action"
