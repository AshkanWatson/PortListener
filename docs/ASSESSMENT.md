# PortListener 2.0 — Technical Assessment (Phase 1)

Repository audited at commit `0bb4e26` ("Adding Some Intro").
License: MIT, Copyright (c) 2023 Ashkan (preserved unchanged).

## 1. Existing functionality

`PortListener.sh` (45 lines of Bash) is a single interactive loop:

- Clears the terminal and prints an ASCII banner plus author credit.
- Prompts interactively for a server IP and a port.
- Polls that one target every 60 seconds using `nc -z -w5 "$IP" "$PORT"`.
- On **any single** failed check, runs `shutdown -r now` immediately and appends a
  timestamp to `/var/log/reboot.log`; successful checks are printed to stdout and
  startup is appended to `$HOME/Desktop/script.log`.
- The README documents manual log-file creation and starting the script via
  `/etc/rc.local` (with a hand-written `rc-local.service`).

Original purpose worth preserving: automatic detection of an unreachable port and
automated recovery to restore availability, with lightweight operation and attribution
to AshkanWatson.

## 2. Existing problems

**Reliability / safety (critical):**
- Reboots the machine after **one** failed probe — a transient network blip, DNS hiccup,
  or an unreachable *remote* host triggers a local reboot. There is no failure threshold,
  cooldown, attempt limit, or dry-run mode.
- No state tracking, no distinction between DNS/timeout/refused/HTTP errors, no recovery
  verification.
- Single target only; a blocking `nc` call stalls the loop.
- Depends on `nc` (netcat-openbsd vs netcat-traditional flag differences) and runs under
  `/etc/rc.local` as **root**, with `shutdown -r now` available at all times.

**Security (critical):**
- Unquoted `$IP`, `$PORT`, and `$SCRIPT_LOG_FILE` allow word splitting, globbing, and
  argument/option injection into `nc` and redirection targets (e.g. `-e /bin/sh`).
- `$HOME/Desktop/script.log` depends on interactive root's `$HOME` and may not exist,
  causing silent write failures.
- Unrestricted root execution of `shutdown` with no allowlist or privilege separation.

**Architecture / maintainability:**
- Interactive prompts make it unusable as a systemd service.
- No configuration file, no HTTP/HTTPS checks, no notifications, no structured logs,
  no log rotation, no history, no CLI, no tests, no signal handling, no graceful shutdown.
- README has typos (`rc.loacl`) and fragile manual setup instructions.

## 3. Proposed architecture

Replace the Bash script with a lightweight Python 3.11+ asyncio application. Bash is not
retained as the runtime because safe concurrent monitoring, HTTP/TLS checks, structured
logging, state machines, validation, and testability are not practical in Bash.

Modules (separation of concerns):
- `config.py` — safe YAML loading (`yaml.safe_load` with duplicate-key rejection), strict
  schema validation, size/length limits, environment-variable secrets, permission checks.
- `state.py` — `HealthState` enum (`HEALTHY`, `DEGRADED`, `UNAVAILABLE`, `RECOVERING`,
  `RECOVERED`), per-target state machine, consecutive-failure/threshold logic, cooldowns,
  downtime accounting, error classification.
- `health_checks.py` — async TCP/HTTP/HTTPS probes via `asyncio.open_connection` +
  `ssl`, DNS resolution via `getaddrinfo`, IPv4/IPv6, bounded reads, timeouts.
- `monitor.py` — one asyncio task per enabled target, per-target lock (no overlapping
  checks), exception isolation, controlled shutdown, one-shot `check` support.
- `recovery.py` — pluggable executor (sudo-based least privilege), systemd service
  restart with `is-active` verification, allowlisted custom argv commands, strictly
  guarded optional local-only reboot, dry-run mode.
- `notifications/` — modular provider interface + Telegram provider
  (`urllib.request` in a worker thread), non-blocking dispatch with cooldowns,
  token redaction.
- `logging_config.py` — rotating file + console logging, UTC timestamps, redaction and
  log-injection sanitization.
- `history.py` — optional SQLite history/checks/recoveries/state snapshots with retention.
- `cli.py` / `main.py` — `start`, `stop`, `status`, `check`, `logs`, `targets`, `history`,
  `validate-config`, `--dry-run`.

Runtime privilege model: monitoring runs as unprivileged `portlistener` user;
recovery actions go through narrow sudoers rules generated from a root-owned allowlist
(configured services/commands only). No arbitrary root command execution.

## 4. Migration strategy

1. Implement core modules + tests first, then recovery, notifications/history, CLI/systemd.
2. Keep the original `PortListener.sh` archived as `legacy/PortListener.sh` (non-executable)
   for reference and credit; the new `portlistener` console script replaces it.
3. Provide `config/example.yaml`, hardened `install.sh`/`uninstall.sh`, and updated docs
   mapping old variables to the new YAML keys (`INTERVAL` -> `monitoring.interval`,
   `nc -w5` -> `monitoring.timeout`, `shutdown -r now` -> guarded `reboot:`).
4. Preserve MIT LICENSE and original author credit.

## 5. Compatibility issues

- **Linux only for systemd/reboot/sudo recovery**; core monitoring is cross-platform so the
  test suite can run on other OSes. Service names/paths differ across distros, so
  `systemctl` paths, Python interpreter, and sudoers drop-in path are configurable and
  detected by `install.sh`.
- **Breaking change:** v1's interactive prompts and reboot-on-first-failure behavior are
  removed deliberately (see §2). Operators who relied on immediate reboot must explicitly
  enable the guarded reboot strategy and satisfy its safeguards.
- **PEP 668** externally-managed Python environments on newer distros: `install.sh`
  installs into an isolated virtualenv under `/usr/local/lib/portlistener/venv` and
  symlinks `/usr/local/bin/portlistener`, avoiding system-package conflicts.
- Requires Python 3.11+ and PyYAML (installed into the virtualenv by `install.sh`).
