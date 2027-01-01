"""Command-line interface for PortListener."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal

# Fixed argument arrays only; shell=True is never used.
import subprocess  # nosec B404
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .config import Config, ConfigError, load_config
from .health_checks import CheckResult, perform_check
from .history import HistoryStore
from .logging_config import setup_logging
from .monitor import CheckFunction, MonitorEngine, run_one_shot_checks

SERVICE_NAME = "portlistener.service"
EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_USAGE = 2
EXIT_CONFIG = 3
EXIT_SERVICE = 4


def _ts(value: float | None) -> str:
    if value is None:
        return "-"
    try:
        return datetime.fromtimestamp(value, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return "-"


def _json_out(data: object) -> None:
    print(json.dumps(data, indent=2, default=str))


def _service_call(*args: str) -> subprocess.CompletedProcess[str] | None:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return None
    try:
        # Commands and arguments are fixed literals resolved from PATH.
        return subprocess.run(  # nosec B603
            [systemctl, *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _service_active() -> bool:
    result = _service_call("is-active", "--quiet", SERVICE_NAME)
    return result is not None and result.returncode == 0


def _service_installed() -> bool:
    result = _service_call("status", "--no-pager", SERVICE_NAME)
    return result is not None and result.returncode != 4


def _pid_file(config: Config) -> Path:
    return config.security.runtime_dir / "portlistener.pid"


def _running_pid(config: Config) -> int | None:
    pid_file = _pid_file(config)
    try:
        pid = int(pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    if pid <= 1:
        return None
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            return pid
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
            if "portlistener" not in cmdline:
                return None
        except OSError:
            pass
    return pid


def _load_or_exit(args: argparse.Namespace) -> Config:
    try:
        return load_config(args.config)
    except ConfigError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        raise SystemExit(EXIT_CONFIG) from exc


def cmd_start(args: argparse.Namespace) -> int:
    config = _load_or_exit(args)
    if args.verbose:
        config.logging.level = "DEBUG"
    logger = setup_logging(config)
    logger.debug("CLI start invoked (dry_run=%s, detach=%s)", args.dry_run, args.detach)

    if args.detach:
        if os.name != "posix":
            print("--detach is supported on POSIX/Linux only", file=sys.stderr)
            return EXIT_USAGE
        pid_file = _pid_file(config)
        existing = _running_pid(config)
        if existing is not None:
            print(f"PortListener is already running (PID {existing})")
            return EXIT_OK
        config.security.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
        command = [sys.executable, "-m", "portlistener", "start", "--config", str(config.source_path or "")]
        if args.dry_run:
            command.append("--dry-run")
        try:
            with open(os.devnull, "wb") as devnull:
                # argv is built solely from sys.executable and the validated config path.
                proc = subprocess.Popen(  # nosec B603
                    command,
                    stdin=devnull,
                    stdout=devnull,
                    stderr=devnull,
                    start_new_session=True,
                    close_fds=True,
                )
        except OSError as exc:
            print(f"Failed to start detached process: {exc}", file=sys.stderr)
            return EXIT_SERVICE
        tmp_path = pid_file.with_suffix(".tmp")
        try:
            with open(tmp_path, "w", encoding="ascii") as handle:
                handle.write(f"{proc.pid}\n")
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, pid_file)
        except OSError as exc:
            print(f"Failed to write PID file: {exc}", file=sys.stderr)
            return EXIT_SERVICE
        print(f"PortListener started in background (PID {proc.pid}, dry_run={args.dry_run})")
        return EXIT_OK

    engine = MonitorEngine(config, dry_run=args.dry_run, logger=logger)
    try:
        asyncio.run(engine.run())
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
    return EXIT_OK


def cmd_stop(args: argparse.Namespace) -> int:
    config = _load_or_exit(args)
    if _service_installed():
        result = _service_call("stop", SERVICE_NAME)
        if result is None:
            print("Failed to invoke systemctl", file=sys.stderr)
            return EXIT_SERVICE
        print(result.stdout.strip() or f"Stopped {SERVICE_NAME}")
        return EXIT_OK if result.returncode == 0 else EXIT_SERVICE

    pid = _running_pid(config)
    if pid is None:
        try:
            _pid_file(config).unlink(missing_ok=True)
        except OSError:
            pass
        print("PortListener is not running")
        return EXIT_OK
    if os.name != "posix":
        print("Stopping background processes is supported on POSIX/Linux only", file=sys.stderr)
        return EXIT_SERVICE
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print("PortListener is not running")
        return EXIT_OK
    except OSError as exc:
        print(f"Failed to signal PID {pid}: {exc}", file=sys.stderr)
        return EXIT_SERVICE
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _running_pid(config) is None:
            break
        time.sleep(0.1)
    if _running_pid(config) is not None:
        print(f"PortListener (PID {pid}) did not stop within 10 seconds", file=sys.stderr)
        return EXIT_SERVICE
    try:
        _pid_file(config).unlink(missing_ok=True)
    except OSError:
        pass
    print(f"PortListener stopped (PID {pid})")
    return EXIT_OK


def _snapshot_data(config: Config) -> list[dict[str, object]]:
    store = HistoryStore(
        config.history.path,
        enabled=config.history.enabled,
        retention_days=config.history.retention_days,
    )
    with store:
        snapshots = store.get_snapshots()
    by_name = {row["target"]: row for row in snapshots}
    result: list[dict[str, object]] = []
    for target in config.targets:
        snap = by_name.get(target.name, {})
        result.append(
            {
                "name": target.name,
                "host": target.host,
                "port": target.port,
                "protocol": target.protocol,
                "enabled": target.enabled,
                "state": snap.get("state", "NO DATA"),
                "consecutive_failures": snap.get("consecutive_failures", 0),
                "last_check": _ts(snap.get("last_check")),
                "last_success": _ts(snap.get("last_success")),
                "last_recovery_result": snap.get("last_recovery_result", ""),
                "last_recovery_action": snap.get("last_recovery_action", ""),
            }
        )
    return result


def cmd_status(args: argparse.Namespace) -> int:
    config = _load_or_exit(args)
    pid = _running_pid(config)
    active = _service_active()
    if active:
        runtime = f"active (systemd {SERVICE_NAME})"
    elif pid is not None:
        runtime = f"running (PID {pid})"
    else:
        runtime = "stopped"

    rows = _snapshot_data(config)
    if args.json:
        _json_out({"runtime": runtime, "dry_run": args.dry_run, "targets": rows})
        return EXIT_OK
    print(f"PortListener: {runtime}")
    print(f"Config: {config.source_path}")
    print(f"Targets: {sum(1 for r in rows if r['enabled'])} enabled / {len(rows)} configured")
    print()
    header = f"{'TARGET':<22} {'ENDPOINT':<34} {'STATE':<12} {'FAILS':>5} {'LAST CHECK':<20} {'LAST SUCCESS':<20}"
    print(header)
    print("-" * len(header))
    for row in rows:
        endpoint = f"{row['host']}:{row['port']}"
        print(
            f"{str(row['name'])[:22]:<22} {endpoint[:34]:<34} {str(row['state']):<12} "
            f"{row['consecutive_failures']:>5} {str(row['last_check']):<20} "
            f"{str(row['last_success']):<20}"
        )
        if row["last_recovery_result"]:
            print(
                f"  recovery: {row['last_recovery_result']} "
                f"({row['last_recovery_action']})"
            )
    return EXIT_OK


def cmd_check(
    args: argparse.Namespace,
    check_fn: CheckFunction | None = None,
) -> int:
    config = _load_or_exit(args)
    results: list[CheckResult] = asyncio.run(
        run_one_shot_checks(config, check_fn=check_fn or perform_check)
    )
    by_name = {r.target: r for r in results}
    if args.json:
        _json_out(
            [
                {
                    "target": r.target,
                    "ok": r.ok,
                    "latency_ms": r.latency_ms,
                    "error_kind": r.error_kind.value,
                    "error_message": r.error_message,
                }
                for r in results
            ]
        )
    else:
        header = f"{'TARGET':<22} {'ENDPOINT':<34} {'RESULT':<8} {'LATENCY':>10}  DETAIL"
        print(header)
        print("-" * len(header))
        for target in config.enabled_targets():
            result = by_name.get(target.name)
            endpoint = f"{target.protocol}://{target.host}:{target.port}"
            if result is None:
                print(f"{target.name[:22]:<22} {endpoint[:34]:<34} {'SKIP':<8}")
                continue
            outcome = "OK" if result.ok else "FAIL"
            detail = "" if result.ok else f"{result.error_kind.value}: {result.error_message}"
            print(
                f"{result.target[:22]:<22} {endpoint[:34]:<34} {outcome:<8} "
                f"{result.latency_ms:>8.2f}ms  {detail}"
            )
    return EXIT_OK if all(r.ok for r in results) else EXIT_CHECK_FAILED


def cmd_logs(args: argparse.Namespace) -> int:
    config = _load_or_exit(args)
    log_path = config.logging.file
    if not log_path.is_file():
        if _service_active():
            print(f"No log file at {log_path}; try: journalctl -u {SERVICE_NAME} -n {args.lines}")
            return EXIT_OK
        print(f"No log file found at {log_path}")
        return EXIT_OK
    if args.follow:
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            handle.seek(0, os.SEEK_END)
            try:
                while True:
                    line = handle.readline()
                    if line:
                        print(line, end="", flush=True)
                    else:
                        time.sleep(0.25)
            except KeyboardInterrupt:
                return EXIT_OK
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-args.lines :]:
        print(line)
    return EXIT_OK


def cmd_targets(args: argparse.Namespace) -> int:
    config = _load_or_exit(args)
    rows = [
        {
            "name": t.name,
            "host": t.host,
            "port": t.port,
            "protocol": t.protocol,
            "enabled": t.enabled,
            "interval": t.interval or config.monitoring.interval,
            "timeout": t.timeout or config.monitoring.timeout,
            "failure_threshold": t.failure_threshold or config.monitoring.failure_threshold,
            "recovery_strategy": t.recovery.strategy,
            "service": t.recovery.service,
            "command": list(t.recovery.command),
        }
        for t in config.targets
    ]
    if args.json:
        _json_out(rows)
        return EXIT_OK
    header = (
        f"{'NAME':<20} {'ENDPOINT':<32} {'PROTO':<7} {'ENABLED':<8} "
        f"{'INT':>5} {'THR':>4} {'RECOVERY':<14} DETAIL"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        endpoint = f"{row['host']}:{row['port']}"
        detail = row["service"] or " ".join(row["command"])
        print(
            f"{row['name'][:20]:<20} {endpoint[:32]:<32} {row['protocol']:<7} "
            f"{str(row['enabled']):<8} {row['interval']:>5g} {row['failure_threshold']:>4} "
            f"{row['recovery_strategy']:<14} {detail}"
        )
    return EXIT_OK


def cmd_history(args: argparse.Namespace) -> int:
    config = _load_or_exit(args)
    if not config.history.enabled:
        print("Monitoring history is disabled in the configuration")
        return EXIT_OK
    if not config.history.path.is_file():
        print(f"No history database yet at {config.history.path}")
        return EXIT_OK
    store = HistoryStore(
        config.history.path,
        enabled=True,
        retention_days=config.history.retention_days,
    )
    with store:
        if args.recoveries:
            rows = store.get_recoveries(args.target, args.limit)
        elif args.events:
            rows = store.get_events(args.target, args.limit)
        else:
            rows = store.get_checks(args.target, args.limit)
    if args.json:
        _json_out(rows)
        return EXIT_OK
    if not rows:
        print("No records found")
        return EXIT_OK
    if args.recoveries:
        header = f"{'TIME':<20} {'TARGET':<20} {'SUCCESS':<8} {'DRY-RUN':<8} ACTION / DETAIL"
        print(header)
        print("-" * len(header))
        for row in rows:
            print(
                f"{_ts(row['timestamp']):<20} {str(row['target'])[:20]:<20} "
                f"{str(bool(row['success'])):<8} {str(bool(row['dry_run'])):<8} "
                f"{row['action']} ({row['detail']})"
            )
    elif args.events:
        header = f"{'TIME':<20} {'TARGET':<20} {'EVENT':<16} DETAIL"
        print(header)
        print("-" * len(header))
        for row in rows:
            print(
                f"{_ts(row['timestamp']):<20} {str(row['target'])[:20]:<20} "
                f"{row['event_type']:<16} {row['detail']}"
            )
    else:
        header = f"{'TIME':<20} {'TARGET':<20} {'OK':<6} {'STATE':<12} {'LATENCY':>10}  DETAIL"
        print(header)
        print("-" * len(header))
        for row in rows:
            detail = "" if row["ok"] else f"{row['error_kind']}: {row['error_message']}"
            print(
                f"{_ts(row['timestamp']):<20} {str(row['target'])[:20]:<20} "
                f"{str(bool(row['ok'])):<6} {row['state']:<12} "
                f"{row['latency_ms']:>8.2f}ms  {detail}"
            )
    return EXIT_OK


def cmd_validate_config(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        return EXIT_CONFIG
    enabled = len(config.enabled_targets())
    print(f"Configuration is valid: {config.source_path}")
    print(f"Targets: {enabled} enabled / {len(config.targets)} configured")
    print(f"History: {'enabled' if config.history.enabled else 'disabled'}")
    print(f"Telegram: {'enabled' if config.notifications.telegram.enabled else 'disabled'}")
    print(f"Reboot recovery: {'enabled' if config.recovery.reboot.enabled else 'disabled'}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="portlistener",
        description="Linux network monitoring and automatic recovery utility",
    )
    parser.add_argument("--version", action="version", version=f"PortListener {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="YAML configuration file path")
    parser.add_argument("--dry-run", action="store_true", help="simulate recovery without executing it")
    parser.add_argument("--json", action="store_true", help="machine-readable JSON output")
    parser.add_argument("-v", "--verbose", action="store_true", help="enable debug logging")

    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p_start = sub.add_parser("start", help="run the monitoring engine (foreground by default)")
    p_start.add_argument("--detach", action="store_true", help="run in the background with a PID file")
    p_start.add_argument("--dry-run", action="store_true", help="simulate recovery actions only")
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="stop the service or background process")
    p_stop.set_defaults(func=cmd_stop)

    p_status = sub.add_parser("status", help="show service and target health status")
    p_status.set_defaults(func=cmd_status)

    p_check = sub.add_parser("check", help="run one check of all enabled targets and exit")
    p_check.set_defaults(func=cmd_check)

    p_logs = sub.add_parser("logs", help="display recent log lines")
    p_logs.add_argument("-n", "--lines", type=int, default=50, help="number of lines (default: 50)")
    p_logs.add_argument("-f", "--follow", action="store_true", help="follow new log lines")
    p_logs.set_defaults(func=cmd_logs)

    p_targets = sub.add_parser("targets", help="list configured targets")
    p_targets.set_defaults(func=cmd_targets)

    p_history = sub.add_parser("history", help="inspect monitoring history")
    p_history.add_argument("--target", default=None, help="filter by target name")
    p_history.add_argument("-n", "--limit", type=int, default=30, help="maximum rows (default: 30)")
    p_history.add_argument("--recoveries", action="store_true", help="show recovery records")
    p_history.add_argument("--events", action="store_true", help="show state-change events")
    p_history.set_defaults(func=cmd_history)

    p_validate = sub.add_parser("validate-config", help="validate the YAML configuration")
    p_validate.set_defaults(func=cmd_validate_config)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    # Support `portlistener --dry-run` as shorthand for `portlistener start --dry-run`.
    if "--dry-run" in raw and not any(
        arg in {"start", "stop", "status", "check", "logs", "targets", "history", "validate-config"}
        for arg in raw
        if not arg.startswith("-")
    ):
        raw.append("start")
    global_dry_run = "--dry-run" in raw
    args = parser.parse_args(raw)
    args.dry_run = bool(global_dry_run or getattr(args, "dry_run", False))
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_USAGE
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
