# PortListener 2.0

**Linux network monitoring and automatic recovery utility**

PortListener watches TCP ports and HTTP/HTTPS health endpoints, detects persistent
failures using a predictable state machine, and executes carefully guarded recovery
actions — with optional Telegram alerts, rotating logs, SQLite history, and clean
systemd integration.

Originally created by [AshkanWatson](https://github.com/AshkanWatson) as a Bash
script that rebooted a server when a port became unreachable. Version 2.0 is a
complete Python rewrite that preserves the original purpose while eliminating its
unsafe reboot-on-first-failure behavior. See [docs/ASSESSMENT.md](docs/ASSESSMENT.md)
for the full audit of v1.0.

---

## 1. What PortListener does

- Monitors multiple targets concurrently (TCP, HTTP, HTTPS; IPv4 and IPv6).
- Classifies failures (DNS, timeout, refused, TLS, HTTP status/body, protocol).
- Requires **consecutive** failures before declaring a target `UNAVAILABLE`.
- Runs only explicitly configured recovery actions, with cooldowns and attempt limits:
  systemd service restart, allowlisted custom command, or guarded local reboot.
- Sends non-blocking Telegram notifications with token redaction and spam cooldowns.
- Logs structured events to rotating files and optionally records history in SQLite.
- Runs as an unprivileged systemd service; recovery uses narrow sudoers allowlists.
- Supports dry-run mode to preview recovery actions without executing them.

## 2. Features

| Area | Capability |
| --- | --- |
| Monitoring | Concurrent per-target asyncio loops, per-target locks (no overlapping checks), per-target intervals/timeouts/thresholds |
| Protocols | TCP connect, HTTP/HTTPS GET with expected status codes and optional response text validation, TLS verification (toggleable) |
| States | `HEALTHY`, `DEGRADED`, `UNAVAILABLE`, `RECOVERING`, `RECOVERED` |
| Recovery | systemd restart + `is-active` verification, absolute-path allowlisted argv commands, last-resort local-only reboot, dry-run |
| Alerts | Telegram provider, cooldown suppression, non-blocking background dispatch |
| Observability | Rotating logs (UTC timestamps, redaction, injection-safe), optional SQLite checks/recoveries/events/snapshots |
| Operations | `start`, `stop`, `status`, `check`, `logs`, `targets`, `history`, `validate-config`, `--dry-run`, `--json` |
| Security | YAML safe loading with duplicate-key rejection, strict schema validation, permission checks, env-var secrets, least-privilege sudoers rules |

## 3. Architecture overview

```mermaid
flowchart TB
    CFG["config.yaml + environment<br/>(config.py: safe YAML, validation, permissions)"]
    CLI["CLI (cli.py / main.py)<br/>start stop status check logs targets history validate-config"]
    ENG["MonitorEngine (monitor.py)<br/>asyncio task per target, per-target lock"]
    HC["Health checks (health_checks.py)<br/>TCP / HTTP / HTTPS, DNS, IPv4+IPv6"]
    ST["StateRegistry (state.py)<br/>consecutive failures, cooldowns, states"]
    REC["RecoveryEngine (recovery.py)<br/>systemd / command / reboot / dry-run"]
    EXEC["PrivilegedExecutor<br/>sudo -n + narrow sudoers allowlist"]
    NOTIF["NotificationManager<br/>Telegram provider (non-blocking)"]
    HIST["HistoryStore (SQLite)<br/>checks, recoveries, events, snapshots"]
    LOG["Rotating logger<br/>redaction + injection filter"]

    CFG --> CLI
    CFG --> ENG
    CLI --> ENG
    ENG --> HC
    ENG --> ST
    ENG --> REC
    ENG --> NOTIF
    ENG --> HIST
    ENG --> LOG
    REC --> EXEC
    EXEC -->|"systemctl restart / is-active / reboot"| OS["Linux host"]
    NOTIF -->|"HTTPS sendMessage"| TG["Telegram Bot API"]
    HIST --> DB[("history.sqlite3")]
    LOG --> LF[("portlistener.log")]
```

Data flow per target loop: **probe → record check & snapshot → evaluate state →
(if `UNAVAILABLE` and cooldown elapsed) begin recovery → execute/verify →
notify & record result → sleep until next interval**. Failures in one target or
provider never stop other targets.

## 4. Supported Linux distributions

Any systemd-based Linux distribution with Python 3.11+ and `python3-venv`,
including Ubuntu 22.04+, Debian 12+, RHEL/Rocky/Alma 9+, Fedora, and Arch.
Service names and paths (`systemctl`, `sudo`) are configurable in YAML; the
installer detects what is available rather than assuming a distro-specific path.

## 5. Requirements

- Linux with systemd
- Python 3.11 or newer and `python3-venv`
- `sudo` and `visudo` (for narrow recovery privileges)
- PyYAML >= 6.0 (installed automatically by `install.sh` into an isolated venv)
- Root access only during installation

## 6. Installation

```bash
git clone https://github.com/AshkanWatson/PortListener.git
cd PortListener
sudo bash scripts/install.sh
```

The installer:
1. Creates the unprivileged `portlistener` system user.
2. Creates `/etc/portlistener` (0750 `root:portlistener`), `/var/log/portlistener`,
   `/var/lib/portlistener`, and `/run/portlistener` (recreated at boot via tmpfiles.d).
3. Copies `config/example.yaml` to `/etc/portlistener/config.yaml` if absent and
   creates an empty `/etc/portlistener/portlistener.env` (0640) for secrets.
4. Installs the package into `/usr/local/lib/portlistener/venv` and symlinks
   `/usr/local/bin/portlistener`.
5. Validates the config and generates `/etc/sudoers.d/portlistener` (0440) from a
   root-owned allowlist (validated with `visudo -cf`).
6. Installs and enables `portlistener.service`.

Edit `/etc/portlistener/config.yaml` for your environment, then:

```bash
portlistener validate-config
sudo systemctl restart portlistener
portlistener status
```

Options: `install.sh --config PATH`, `--no-start`, `--refresh-allowlist` (re-run
after changing recovery services/commands so sudoers stays in sync).

## 7. Configuration

Default path: `/etc/portlistener/config.yaml` (override with `--config` or
`PORTLISTENER_CONFIG`). Use `chmod 0640 root:portlistener`.

```yaml
monitoring:
  interval: 30               # default check interval in seconds
  timeout: 5                 # default connection timeout
  failure_threshold: 3       # consecutive failures before UNAVAILABLE
  recovery_cooldown: 300

logging:
  level: INFO
  file: /var/log/portlistener/portlistener.log
  max_bytes: 10485760
  backup_count: 5
  console: true

history:
  enabled: true
  path: /var/lib/portlistener/history.sqlite3
  retention_days: 30

notifications:
  cooldown: 300
  telegram:
    enabled: false
    bot_token_env: PORTLISTENER_TELEGRAM_BOT_TOKEN
    chat_id_env: PORTLISTENER_TELEGRAM_CHAT_ID

recovery:
  enabled: true
  max_attempts: 3
  attempts_window: 900
  cooldown: 300
  command_timeout: 60
  reboot:
    enabled: false           # last resort; see safeguards below

targets:
  - name: VPN Server
    host: 192.168.1.100
    port: 443
    protocol: tcp
    enabled: true
    recovery:
      strategy: none

  - name: Website
    host: example.com
    port: 443
    protocol: https
    path: /health
    expected_status: [200]
    response_contains: "ok"   # optional substring check
    tls_verify: true
    recovery:
      strategy: systemd
      service: nginx
```

Per-target optional overrides: `interval`, `timeout`, `failure_threshold`,
`recovery_cooldown`, `recovery.timeout`, `recovery.enabled`.
Protocols: `tcp`, `http`, `https`. Recovery strategies: `none`, `systemd`,
`command`, `reboot`.

Validation rules (run `portlistener validate-config` for details):
- Safe YAML only (`yaml.safe_load` subclass); duplicate keys and Python tags are rejected.
- Config file size <= 1 MiB, at most 200 targets, bounded string lengths.
- Ports 1–65535, valid IPv4/IPv6/hostnames, no control characters or shell metacharacters.
- Group/world-writable config files are rejected; inline Telegram secrets in
  world-readable files are rejected.

## 8. Usage examples

```bash
portlistener start                 # foreground (used by systemd)
portlistener start --dry-run       # foreground, simulate recovery only
portlistener --dry-run             # shorthand for start --dry-run
portlistener start --detach        # background with PID file at /run/portlistener/portlistener.pid
portlistener stop                  # stops systemd service or detached process
portlistener status                # service status + last known state of every target
portlistener status --json
portlistener check                 # one-shot check, exit 0 if all healthy / 1 otherwise
portlistener targets               # list configured targets and recovery strategies
portlistener logs -n 100           # recent log lines
portlistener logs -f               # follow log file
portlistener history -n 30         # recent checks
portlistener history --recoveries  # recovery attempts and results
portlistener history --events      # state transitions
portlistener history --target "Website" --json
portlistener validate-config
portlistener --version
```

## 9. systemd integration

Install the unit with `scripts/install.sh`, or manually copy
`systemd/portlistener.service` and `systemd/portlistener.tmpfiles.conf`:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now portlistener
sudo systemctl status portlistener
sudo journalctl -u portlistener -f
```

The service runs as `portlistener` with `Restart=on-failure`, `RestartSec=5`,
`ProtectSystem=strict`, `ProtectHome=yes`, empty capability sets, and write access
restricted to `/var/log/portlistener`, `/var/lib/portlistener`, `/run/portlistener`.
`NoNewPrivileges=no` is intentional so non-interactive `sudo` can invoke the
narrow allowlisted recovery commands. SIGTERM/SIGINT trigger graceful cancellation
of monitoring tasks and notification draining.

## 10. Telegram configuration

1. Create a bot via [@BotFather](https://t.me/BotFather) and obtain its token and chat ID.
2. Store credentials in `/etc/portlistener/portlistener.env` (mode 0640, `root:portlistener`):

```bash
PORTLISTENER_TELEGRAM_BOT_TOKEN=123456789:YOUR_BOT_TOKEN
PORTLISTENER_TELEGRAM_CHAT_ID=-1001234567890
```

3. Enable the provider in `config.yaml`:

```yaml
notifications:
  cooldown: 300
  telegram:
    enabled: true
    bot_token_env: PORTLISTENER_TELEGRAM_BOT_TOKEN
    chat_id_env: PORTLISTENER_TELEGRAM_CHAT_ID
```

Notifications are sent asynchronously so Telegram outages never delay monitoring.
Delivery errors log only HTTP status/exception type — never the bot token.
Cooldowns suppress repeated identical alerts per target.

## 11. Recovery strategies

**State flow:** `HEALTHY` → (1 failure) `DEGRADED` → (N consecutive failures)
`UNAVAILABLE` → (cooldown & attempts allow) `RECOVERING` → `RECOVERED` → `HEALTHY`.
A successful check resets consecutive failures and downtime; downtime and last
success/failure timestamps are tracked per target.

### A. systemd service recovery

```yaml
targets:
  - name: Website
    host: 127.0.0.1
    port: 80
    protocol: http
    recovery:
      strategy: systemd
      service: nginx
```

Executes `/usr/bin/sudo -n /usr/bin/systemctl restart nginx.service`, then
verifies `/usr/bin/systemctl is-active nginx.service`. Both exact command lines
must be present in `/etc/sudoers.d/portlistener` (generated by `install.sh`).

### B. Custom command recovery

```yaml
security:
  allowed_executables:
    - /usr/bin/systemctl

targets:
  - name: API
    host: 127.0.0.1
    port: 8080
    recovery:
      strategy: command
      command: ["/usr/bin/systemctl", "restart", "my-api.service"]
```

Commands must be **lists** (never shell strings), with an absolute executable in
`security.allowed_executables`, no control characters or shell metacharacters,
and an explicit sudoers entry generated at install time. Commands are re-validated
immediately before execution. No command is ever taken from a monitored endpoint.

### C. Server reboot (last resort)

```yaml
recovery:
  reboot:
    enabled: true
    min_failures: 10
    min_recovery_attempts: 3
    cooldown: 3600
    max_attempts: 1
    require_service_recovery: true
```

**All** safeguards must pass before a reboot is requested:
1. `recovery.reboot.enabled: true` (default: false).
2. Target is **local** (loopback or a local interface address). A remote target
   failure never reboots this machine.
3. Consecutive failures >= `max(failure_threshold, min_failures)`.
4. Total failed recovery attempts >= `min_recovery_attempts`.
5. Service-level recovery is configured and has failed (unless
   `require_service_recovery: false` is explicitly set).
6. Reboot cooldown elapsed and `max_attempts` not exceeded.
7. Decision is logged at `CRITICAL` with full context before `systemctl reboot`.

Remote host recovery, if needed, must be implemented as a separate explicitly
authenticated mechanism (e.g. an SSH-based runbook) — PortListener does not do it.

### D. Dry-run mode

```bash
portlistener --dry-run
portlistener start --dry-run --config /etc/portlistener/config.yaml
```

Simulates all state transitions and logs exactly what recovery would have
executed. No subprocess is spawned and no reboot is requested.

## 12. Troubleshooting

| Symptom | Check |
| --- | --- |
| `Configuration error` on startup | Run `portlistener validate-config`; check permissions (`0640 root:portlistener`) and env vars |
| Recovery fails with sudo error | Verify `/etc/sudoers.d/portlistener` matches the configured service/command; re-run `install.sh --refresh-allowlist` |
| `Cannot open log file` warning | Ensure `/var/log/portlistener` exists and is writable by `portlistener` |
| HTTPS checks always fail | Verify `tls_verify` and certificate SANs; use `portlistener check` for details |
| No Telegram messages | Check `PORTLISTENER_TELEGRAM_*` in `portlistener.env`, `notifications.telegram.enabled`, and log warnings |
| `DEGRADED` but no recovery | Expected: recovery triggers only after `failure_threshold` consecutive failures |
| Service won't start | `systemctl status portlistener`, `journalctl -u portlistener -n 50` |

## 13. Security considerations

- **No command injection:** all process execution uses argv arrays via `asyncio.create_subprocess_exec` or `subprocess` without `shell=True`; arguments are validated against control characters and shell metacharacters.
- **Safe YAML:** custom `SafeLoader` rejects duplicate keys and disallows arbitrary Python object construction; config size, target count, and field lengths are bounded.
- **Least privilege:** monitoring runs as `portlistener`; sudoers grants only exact configured systemctl argv entries, with `noexec` and `env_reset`. Reboot permission is granted only when explicitly enabled.
- **Secret hygiene:** credentials come from environment variables (0640 env file), never logged; a redacting filter removes tokens from log records and control characters prevent log injection.
- **File permissions:** config/log/history/PID directories are group-restricted; PID files are written atomically with mode 0600.
- **No remote response execution:** monitored HTTP/TCP responses are only inspected, never interpreted as commands.
- **TLS verification** enabled by default for HTTPS targets.

## 14. Development setup

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
```

Code style: type hints, docstrings, `ruff check`, `bandit -r portlistener`.

## 15. Testing

```bash
pytest -q
ruff check portlistener scripts tests
bandit -r portlistener scripts/generate_sudoers.py -q
```

Tests use local ephemeral TCP/HTTP/HTTPS servers and mocked executors; they never
reboot the machine or execute real recovery commands. POSIX permission tests are
skipped on non-POSIX development hosts.

## 16. Uninstallation

```bash
sudo bash scripts/uninstall.sh          # preserves config, logs, and history
sudo bash scripts/uninstall.sh --purge  # also removes config, data, and the service user
```

## 17. License

MIT License — Copyright (c) 2023 Ashkan. Preserved from the original repository;
see [LICENSE](LICENSE).
