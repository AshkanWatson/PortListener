# Changelog

All notable changes to PortListener are documented here.

## [2.0.0] — 2026-12-31

### Added
- Complete Python 3.11+ asyncio rewrite with modular architecture (`config`, `state`,
  `health_checks`, `monitor`, `recovery`, `notifications`, `history`, `logging_config`, `cli`).
- Concurrent multi-target monitoring with per-target interval/timeout/threshold overrides
  and per-target locks preventing overlapping checks.
- TCP, HTTP, and HTTPS probes with expected status codes, optional response-body substring
  validation, TLS verification, DNS error handling, and IPv4/IPv6 support.
- Deterministic health states: `HEALTHY`, `DEGRADED`, `UNAVAILABLE`, `RECOVERING`, `RECOVERED`;
  consecutive-failure thresholds, downtime tracking, error classification, recovery cooldowns.
- Guarded recovery engine: systemd service restart with `is-active` verification,
  allowlisted absolute-path custom commands, last-resort local-only reboot with multiple
  safeguards, and full dry-run mode.
- Non-blocking Telegram notifications with env-var credentials, cooldowns, and token redaction.
- Rotating UTC logs with redaction/log-injection filtering and optional SQLite history.
- CLI: `start`, `stop`, `status`, `check`, `logs`, `targets`, `history`, `validate-config`,
  `--dry-run`, `--json`, `--config`.
- systemd unit, tmpfiles.d snippet, install/uninstall scripts, and strict sudoers allowlist generator.
- Comprehensive pytest suite (99 passing tests), ruff and bandit checks.
- Architecture assessment (`docs/ASSESSMENT.md`), README, CONTRIBUTING.md, example config.

### Removed / Changed
- Removed interactive Bash script `PortListener.sh` from the runtime (archived at
  `legacy/PortListener.sh` for reference). Reasons: unsafe unquoted variable expansion,
  root execution, immediate reboot on a single failed check (including remote targets),
  no state tracking, no concurrency, and no testability.
- Removed `/etc/rc.local` setup and manual `$HOME/Desktop/script.log` / `/var/log/reboot.log`
  logging in favor of systemd and rotated `/var/log/portlistener/portlistener.log`.
- Preserved MIT LICENSE and original author credit.

## [1.0.0] — 2023

- Initial Bash port listener (`nc -z -w5`) with interactive IP/port prompts and
  reboot-on-failure behavior.
