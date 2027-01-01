"""Automatic recovery engine with strict least-privilege execution.

Supported strategies:
  * ``systemd`` — restart a configured systemd unit and verify ``is-active``.
  * ``command`` — execute an explicitly configured absolute-path argv command.
  * ``reboot``  — last-resort local-only reboot behind multiple safeguards.
  * ``none``    — no direct recovery (reboot escalation may still apply).

All subprocess calls use argument arrays (never a shell string), enforce timeouts,
capture bounded output, and go through a pluggable :class:`PrivilegedExecutor`.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import posixpath
import re
import socket
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from .config import SERVICE_NAME_RE, Config, TargetConfig
from .state import TargetState

MAX_CAPTURE_BYTES = 8192
LOCAL_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})
SERVICE_UNIT_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
SHELL_META_RE = re.compile(r"[;|&$`<>\n\r\x00]")
_UNIX = os.name == "posix"


def sanitize_output(text: str) -> str:
    """Bound and strip control characters from captured subprocess output."""
    cleaned = "".join(ch if ch.isprintable() or ch in "\t" else "?" for ch in text)
    return cleaned.strip()[:1024]


def validate_recovery_command(
    command: tuple[str, ...] | list[str],
    allowed_executables: tuple[str, ...],
) -> tuple[str, ...]:
    """Re-validate a recovery argv immediately before execution."""
    if not command or not isinstance(command, (tuple, list)):
        raise ValueError("recovery command must be a non-empty argument list")
    argv = tuple(command)
    for arg in argv:
        if not isinstance(arg, str) or not arg or len(arg) > 1024:
            raise ValueError("invalid recovery command argument")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in arg) or SHELL_META_RE.search(arg):
            raise ValueError("recovery command contains forbidden characters")
    executable = posixpath.normpath(argv[0])
    if not posixpath.isabs(executable):
        raise ValueError("recovery executable must be an absolute path")
    allowed = {posixpath.normpath(item) for item in allowed_executables}
    if executable not in allowed:
        raise ValueError(f"executable {executable!r} is not allowlisted")
    return argv


def local_interface_addresses() -> set[str]:
    """Best-effort enumeration of addresses assigned to local interfaces."""
    addresses: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addresses.add(str(info[4][0]))
    except OSError:
        pass
    if _UNIX:
        try:
            import fcntl
            import struct

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                for name in socket.if_nameindex():
                    try:
                        data = fcntl.ioctl(
                            sock.fileno(),
                            0x8915,  # SIOCGIFADDR
                            struct.pack("256s", name[1].encode("utf-8")[:15]),
                        )
                        addresses.add(socket.inet_ntoa(data[20:24]))
                    except OSError:
                        continue
        except (ImportError, OSError):
            pass
        try:
            with open("/proc/net/if_inet6", encoding="ascii") as handle:
                for line in handle:
                    parts = line.split()
                    if len(parts) >= 2:
                        hex_groups = [parts[0][i : i + 4] for i in range(0, 32, 4)]
                        try:
                            addresses.add(str(ipaddress.IPv6Address(":".join(hex_groups))))
                        except ValueError:
                            continue
        except OSError:
            pass
    return addresses


def is_local_host(host: str) -> bool:
    """Return True only for loopback or an address assigned to this machine."""
    candidate = host.strip().lower().rstrip(".")
    if candidate in LOCAL_HOSTNAMES:
        return True
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        # Resolve hostnames and verify every resolved address is local (fail closed).
        try:
            infos = socket.getaddrinfo(candidate, None)
        except OSError:
            return False
        if not infos:
            return False
        local = local_interface_addresses()
        return all(str(info[4][0]) in local for info in infos)
    if ip.is_loopback:
        return True
    return str(ip) in local_interface_addresses()


@dataclass(slots=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


class PrivilegedExecutor(ABC):
    """Executes a pre-validated argv command with a hard timeout."""

    @abstractmethod
    async def execute(self, argv: tuple[str, ...], timeout: float) -> CommandResult:
        """Execute ``argv`` and return its result; never raise on process failure."""


class SudoExecutor(PrivilegedExecutor):
    """Runs allowlisted commands via non-interactive sudo (narrow sudoers rules)."""

    def __init__(self, sudo_path: str = "/usr/bin/sudo") -> None:
        self.sudo_path = sudo_path

    async def execute(self, argv: tuple[str, ...], timeout: float) -> CommandResult:
        full_argv = (self.sudo_path, "-n", *argv)
        return await _run_subprocess(full_argv, timeout)


class DirectExecutor(PrivilegedExecutor):
    """Direct execution, permitted only when running as root AND explicitly enabled."""

    def __init__(self, allow_root: bool = False) -> None:
        self.allow_root = allow_root

    async def execute(self, argv: tuple[str, ...], timeout: float) -> CommandResult:
        euid = getattr(os, "geteuid", lambda: -1)()
        if euid != 0 or not self.allow_root:
            return CommandResult(
                returncode=126,
                stderr="direct privileged execution is not permitted",
            )
        return await _run_subprocess(argv, timeout)


async def _run_subprocess(argv: tuple[str, ...], timeout: float) -> CommandResult:
    """Run an argv array with bounded output capture and timeout kill."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=_UNIX,
        )
    except (OSError, ValueError) as exc:
        return CommandResult(returncode=127, stderr=sanitize_output(f"{type(exc).__name__}: {exc}"))
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        await _terminate_process(process)
        try:
            await asyncio.wait_for(process.communicate(), timeout=2.0)
        except (TimeoutError, OSError):
            pass
        return CommandResult(
            returncode=124,
            stdout=sanitize_output(""),
            stderr="command timed out",
            timed_out=True,
        )
    return CommandResult(
        returncode=process.returncode if process.returncode is not None else -1,
        stdout=sanitize_output(stdout.decode("utf-8", errors="replace")[:MAX_CAPTURE_BYTES]),
        stderr=sanitize_output(stderr.decode("utf-8", errors="replace")[:MAX_CAPTURE_BYTES]),
    )


async def _terminate_process(process: asyncio.subprocess.Process) -> None:
    try:
        if _UNIX:
            try:
                os.killpg(process.pid, 15)
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(process.wait(), timeout=1.0)
                return
            except TimeoutError:
                os.killpg(process.pid, 9)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError, OSError, RuntimeError):
        pass


@dataclass(slots=True)
class RecoveryDecision:
    action: str
    argv: tuple[str, ...] = ()
    verify_service: str = ""
    is_reboot: bool = False
    reason: str = ""
    perform: bool = True


@dataclass(slots=True)
class RecoveryResult:
    target: str
    action: str
    success: bool
    dry_run: bool
    started_at: float
    finished_at: float
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    reason: str = ""
    would_execute: tuple[str, ...] = field(default_factory=tuple)


class RecoveryEngine:
    """Selects and executes guarded recovery actions for a target."""

    def __init__(
        self,
        config: Config,
        executor: PrivilegedExecutor | None = None,
        *,
        dry_run: bool = False,
        logger: logging.Logger | None = None,
        clock: Callable[[], float] = time.time,
        is_local: Callable[[str], bool] = is_local_host,
    ) -> None:
        self.config = config
        self.logger = logger or logging.getLogger("portlistener.recovery")
        self.clock = clock
        self.is_local = is_local
        self.dry_run = dry_run
        self.executor: PrivilegedExecutor = executor or (
            DirectExecutor(config.security.allow_direct_root)
            if getattr(os, "geteuid", lambda: -1)() == 0
            else SudoExecutor(config.security.sudo_path)
        )

    @staticmethod
    def normalize_unit(service: str) -> str:
        """Normalize a service name to its systemd unit name (matching sudoers rules)."""
        if not SERVICE_NAME_RE.match(service):
            raise ValueError(f"invalid systemd service name: {service!r}")
        return service if "." in service else f"{service}.service"

    def _service_argv(self, service: str, operation: str) -> tuple[str, ...]:
        return (self.config.security.systemctl_path, operation, self.normalize_unit(service))

    def evaluate_reboot(self, target: TargetConfig, state: TargetState) -> tuple[bool, str]:
        """Evaluate all reboot safeguards; returns (allowed, reason)."""
        rb = self.config.recovery.reboot
        if not rb.enabled:
            return False, "reboot is disabled"
        if not self.is_local(target.host):
            return False, "reboot is restricted to local targets (remote target)"
        threshold = target.failure_threshold or self.config.monitoring.failure_threshold
        required_failures = max(threshold, rb.min_failures)
        if state.consecutive_failures < required_failures:
            return False, (
                f"insufficient consecutive failures ({state.consecutive_failures}/{required_failures})"
            )
        if state.total_recovery_attempts < rb.min_recovery_attempts:
            return False, (
                f"insufficient recovery attempts "
                f"({state.total_recovery_attempts}/{rb.min_recovery_attempts})"
            )
        if state.reboot_attempts >= rb.max_attempts:
            return False, f"reboot attempt limit reached ({rb.max_attempts})"
        now = self.clock()
        if state.last_reboot_attempt is not None and now - state.last_reboot_attempt < rb.cooldown:
            return False, "reboot cooldown has not elapsed"
        has_service_recovery = target.recovery.strategy in ("systemd", "command")
        if rb.require_service_recovery:
            if not has_service_recovery:
                return False, "service-level recovery is not configured for this target"
            if state.last_recovery_result != "failed":
                return False, "service-level recovery has not failed yet"
        return True, "all reboot safeguards satisfied"

    def _decide(self, target: TargetConfig, state: TargetState) -> RecoveryDecision:
        strategy = target.recovery.strategy
        if strategy == "systemd":
            try:
                unit = self.normalize_unit(target.recovery.service)
                argv = self._service_argv(unit, "restart")
            except ValueError as exc:
                return RecoveryDecision("invalid-action", reason=str(exc), perform=False)
            return RecoveryDecision(
                action=f"systemd restart {unit}",
                argv=argv,
                verify_service=target.recovery.service,
                reason="configured systemd service recovery",
            )
        if strategy == "command":
            try:
                argv = validate_recovery_command(
                    target.recovery.command, self.config.security.allowed_executables
                )
            except ValueError as exc:
                return RecoveryDecision("invalid-action", reason=str(exc), perform=False)
            return RecoveryDecision(
                action=f"custom command {argv[0]}",
                argv=argv,
                reason="configured custom recovery command",
            )
        allowed, reason = self.evaluate_reboot(target, state)
        if strategy == "reboot" or strategy == "none":
            if allowed:
                return RecoveryDecision(
                    action="server reboot",
                    argv=tuple(self.config.recovery.reboot.command),
                    is_reboot=True,
                    reason=reason,
                )
            return RecoveryDecision(
                action="no action",
                reason=f"no service recovery configured; reboot denied: {reason}",
                perform=False,
            )
        return RecoveryDecision("no action", reason="recovery disabled", perform=False)

    def _timeout(self, target: TargetConfig) -> float:
        return target.recovery.timeout or self.config.recovery.command_timeout

    async def recover(self, target: TargetConfig, state: TargetState) -> RecoveryResult:
        """Execute the selected recovery strategy for ``target``."""
        started_at = self.clock()
        decision = self._decide(target, state)
        if not decision.perform:
            self.logger.info(
                "Recovery skipped for %s: %s", target.name, sanitize_output(decision.reason)
            )
            return RecoveryResult(
                target=target.name,
                action=decision.action,
                success=False,
                dry_run=self.dry_run,
                started_at=started_at,
                finished_at=self.clock(),
                reason=decision.reason,
            )

        if self.dry_run:
            self.logger.info(
                "DRY-RUN recovery for %s: would execute %s (%s)",
                target.name,
                " ".join(decision.argv),
                decision.action,
            )
            return RecoveryResult(
                target=target.name,
                action=f"DRY-RUN: {decision.action}",
                success=True,
                dry_run=True,
                started_at=started_at,
                finished_at=self.clock(),
                reason=decision.reason,
                would_execute=decision.argv,
            )

        if decision.is_reboot:
            self.logger.critical(
                "REBOOT DECISION for target %s (%s:%d): %s; failed checks=%d, "
                "recovery attempts=%d, executing %s",
                target.name,
                target.host,
                target.port,
                decision.reason,
                state.consecutive_failures,
                state.total_recovery_attempts,
                " ".join(decision.argv),
            )
            return await self._execute(target, decision, state, started_at)

        result = await self._execute(target, decision, state, started_at)
        if not result.success:
            # The current recovery attempt has already been counted by begin_recovery();
            # reflect its failure when evaluating last-resort reboot escalation.
            attempted = replace(state, last_recovery_result="failed")
            allowed, reason = self.evaluate_reboot(target, attempted)
            if allowed:
                reboot_decision = RecoveryDecision(
                    action="server reboot",
                    argv=tuple(self.config.recovery.reboot.command),
                    is_reboot=True,
                    reason=reason,
                )
                self.logger.critical(
                    "REBOOT DECISION for target %s after failed service recovery (%s): %s",
                    target.name,
                    decision.action,
                    reason,
                )
                reboot_result = await self._execute(target, reboot_decision, state, started_at)
                reboot_result.reason = f"escalated after {decision.action} failed: {result.reason}"
                return reboot_result
        return result

    async def _execute(
        self,
        target: TargetConfig,
        decision: RecoveryDecision,
        state: TargetState,
        started_at: float,
    ) -> RecoveryResult:
        timeout = self._timeout(target)
        self.logger.info(
            "Recovery started for %s: %s (timeout %gs)", target.name, decision.action, timeout
        )
        command_result = await self.executor.execute(decision.argv, timeout)
        success = command_result.returncode == 0 and not command_result.timed_out
        reason = "command succeeded"
        if command_result.timed_out:
            reason = "command timed out"
        elif command_result.returncode != 0:
            reason = f"command exited with code {command_result.returncode}"
        if success and decision.verify_service:
            verify_argv = self._service_argv(decision.verify_service, "is-active")
            verify_result = await self.executor.execute(verify_argv, min(timeout, 15.0))
            if verify_result.returncode != 0 or "active" not in verify_result.stdout:
                success = False
                reason = (
                    f"service verification failed (is-active: {verify_result.stdout or verify_result.stderr})"
                )
        if decision.is_reboot and success:
            self.state_reboot(state)
        result = RecoveryResult(
            target=target.name,
            action=decision.action,
            success=success,
            dry_run=False,
            started_at=started_at,
            finished_at=self.clock(),
            returncode=command_result.returncode,
            stdout=command_result.stdout,
            stderr=command_result.stderr,
            reason=reason,
        )
        log = self.logger.critical if decision.is_reboot else self.logger.info
        log(
            "Recovery %s for %s: %s (action=%s, rc=%s, %s)",
            "succeeded" if success else "failed",
            target.name,
            sanitize_output(reason),
            decision.action,
            command_result.returncode,
            "reboot requested" if decision.is_reboot else "service/command",
        )
        return result

    def state_reboot(self, state: TargetState) -> None:
        state.reboot_attempts += 1
        state.last_reboot_attempt = self.clock()
