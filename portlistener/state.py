"""Predictable, testable per-target health state machine."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from .config import Config, TargetConfig
from .health_checks import CheckResult, ErrorCategory


class HealthState(str, Enum):
    """Lifecycle states for a monitored target."""

    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"
    RECOVERING = "RECOVERING"
    RECOVERED = "RECOVERED"


@dataclass(slots=True)
class StateEvent:
    """An observable state-machine transition or recovery trigger."""

    kind: str  # "state_changed" | "recovery_required"
    target: str
    previous: HealthState
    current: HealthState
    reason: str = ""


@dataclass(slots=True)
class TargetState:
    """Mutable health and recovery state for one target."""

    name: str
    state: HealthState = HealthState.HEALTHY
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    consecutive_transient_failures: int = 0
    last_success: float | None = None
    last_failure: float | None = None
    last_check: float | None = None
    last_error: str = ""
    last_error_kind: ErrorCategory = ErrorCategory.NONE
    last_state_change: float = field(default_factory=time.time)
    downtime_start: float | None = None
    recovery_attempts: int = 0
    total_recovery_attempts: int = 0
    last_recovery_attempt: float | None = None
    last_recovery_result: str = ""
    last_recovery_action: str = ""
    reboot_attempts: int = 0
    last_reboot_attempt: float | None = None
    notifications: dict[str, float] = field(default_factory=dict)

    def downtime_seconds(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        if self.downtime_start is None or self.state == HealthState.HEALTHY:
            return 0.0
        return max(0.0, now - self.downtime_start)

    def as_dict(self, now: float | None = None) -> dict[str, object]:
        """Serializable summary for CLI display."""
        now = time.time() if now is None else now
        return {
            "name": self.name,
            "state": self.state.value,
            "consecutive_failures": self.consecutive_failures,
            "consecutive_successes": self.consecutive_successes,
            "last_success": self.last_success,
            "last_failure": self.last_failure,
            "last_check": self.last_check,
            "last_error": self.last_error,
            "last_error_kind": self.last_error_kind.value,
            "downtime_seconds": round(self.downtime_seconds(now), 1),
            "recovery_attempts": self.recovery_attempts,
            "last_recovery_attempt": self.last_recovery_attempt,
            "last_recovery_result": self.last_recovery_result,
            "last_recovery_action": self.last_recovery_action,
        }


class StateRegistry:
    """Owns all per-target states and applies deterministic transitions."""

    def __init__(
        self,
        config: Config,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.clock = clock
        self.states: dict[str, TargetState] = {
            target.name: TargetState(name=target.name, last_state_change=clock())
            for target in config.targets
        }

    def get(self, name: str) -> TargetState | None:
        return self.states.get(name)

    def _transition(
        self, state: TargetState, new_state: HealthState, reason: str
    ) -> StateEvent | None:
        if state.state == new_state:
            return None
        previous = state.state
        state.state = new_state
        state.last_state_change = self.clock()
        return StateEvent("state_changed", state.name, previous, new_state, reason)

    def record_check(
        self, target: TargetConfig, result: CheckResult
    ) -> list[StateEvent]:
        """Update state from a check result and return resulting events."""
        now = self.clock()
        state = self.states[target.name]
        state.last_check = now
        events: list[StateEvent] = []

        if result.ok:
            state.consecutive_failures = 0
            state.consecutive_transient_failures = 0
            state.consecutive_successes += 1
            state.last_success = now
            state.last_error = ""
            state.last_error_kind = ErrorCategory.NONE
            state.downtime_start = None
            state.recovery_attempts = 0
            if state.state in (HealthState.UNAVAILABLE, HealthState.RECOVERING):
                new_state = HealthState.RECOVERED
                reason = "check succeeded after outage"
            elif state.state == HealthState.RECOVERED:
                new_state = HealthState.HEALTHY
                reason = "confirmed healthy after recovery"
            else:
                new_state = HealthState.HEALTHY
                reason = "check succeeded"
            event = self._transition(state, new_state, reason)
            if event:
                events.append(event)
            return events

        state.consecutive_successes = 0
        state.consecutive_failures += 1
        state.last_failure = now
        state.last_error = result.error_message
        state.last_error_kind = result.error_kind
        if state.downtime_start is None:
            state.downtime_start = now
        if result.error_kind.is_transient:
            state.consecutive_transient_failures += 1
        else:
            state.consecutive_transient_failures = 0

        threshold = target.failure_threshold or self.config.monitoring.failure_threshold
        if state.consecutive_failures >= threshold:
            if state.state != HealthState.RECOVERING:
                event = self._transition(
                    state,
                    HealthState.UNAVAILABLE,
                    f"{state.consecutive_failures} consecutive failures "
                    f"(threshold {threshold}, {result.error_kind.value})",
                )
                if event:
                    events.append(event)
        elif state.state != HealthState.RECOVERING:
            event = self._transition(
                state,
                HealthState.DEGRADED,
                f"transient failure {state.consecutive_failures}/{threshold} "
                f"({result.error_kind.value})",
            )
            if event:
                events.append(event)

        if state.state == HealthState.UNAVAILABLE and self.recovery_eligible(target, now):
            events.append(
                StateEvent(
                    "recovery_required",
                    target.name,
                    state.state,
                    state.state,
                    f"unavailable after {state.consecutive_failures} failures",
                )
            )
        return events

    def recovery_eligible(self, target: TargetConfig, now: float | None = None) -> bool:
        """True when a recovery attempt is allowed by attempt limits and cooldown."""
        now = self.clock() if now is None else now
        state = self.states[target.name]
        if not self.config.recovery.enabled or not target.recovery.enabled:
            return False
        max_attempts = self.config.recovery.max_attempts
        window = self.config.recovery.attempts_window
        if state.last_recovery_attempt is not None and now - state.last_recovery_attempt > window:
            state.recovery_attempts = 0
        if state.recovery_attempts >= max_attempts:
            return False
        cooldown = target.recovery_cooldown or self.config.monitoring.recovery_cooldown
        if state.last_recovery_attempt is not None and now - state.last_recovery_attempt < cooldown:
            return False
        return True

    def begin_recovery(self, name: str, action: str) -> StateEvent | None:
        """Mark a target as RECOVERING before starting a recovery action."""
        now = self.clock()
        state = self.states[name]
        state.recovery_attempts += 1
        state.total_recovery_attempts += 1
        state.last_recovery_attempt = now
        state.last_recovery_action = action
        event = self._transition(state, HealthState.RECOVERING, f"recovery started: {action}")
        # Keep RECOVERING even if already marked RECOVERING for clarity of event log.
        return event or StateEvent("recovery_started", name, state.state, state.state, action)

    def finish_recovery(self, name: str, success: bool, action: str, detail: str) -> StateEvent | None:
        """Record a recovery outcome and transition out of RECOVERING."""
        state = self.states[name]
        state.last_recovery_result = "success" if success else "failed"
        state.last_recovery_action = action
        if success:
            return self._transition(state, HealthState.RECOVERED, f"recovery succeeded: {action} {detail}".strip())
        return self._transition(state, HealthState.UNAVAILABLE, f"recovery failed: {action} {detail}".strip())

    def record_reboot(self, name: str) -> None:
        state = self.states[name]
        state.reboot_attempts += 1
        state.last_reboot_attempt = self.clock()
