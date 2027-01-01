"""CLI command and exit-code tests."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from portlistener.cli import main
from portlistener.health_checks import CheckResult, ErrorCategory
from tests.conftest import base_config_dict, write_yaml


def _config_file(tmp_path: Path, port: int = 12345) -> Path:
    data = base_config_dict()
    data["targets"][0]["port"] = port
    data["history"]["enabled"] = True
    data["history"]["path"] = str(tmp_path / "history.sqlite3")
    data["logging"]["file"] = str(tmp_path / "portlistener.log")
    return write_yaml(tmp_path / "config.yaml", data)


def test_validate_config_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _config_file(tmp_path)
    assert main(["--config", str(path), "validate-config"]) == 0
    assert "Configuration is valid" in capsys.readouterr().out


def test_validate_config_invalid_returns_config_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_yaml(tmp_path / "bad.yaml", "targets:\n  - name: x\n")
    assert main(["--config", str(path), "validate-config"]) == 3
    assert "Configuration error" in capsys.readouterr().err


def test_targets_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _config_file(tmp_path)
    assert main(["--config", str(path), "targets"]) == 0
    assert "Local TCP" in capsys.readouterr().out
    assert main(["--config", str(path), "--json", "targets"]) == 0
    assert '"protocol": "tcp"' in capsys.readouterr().out


def test_check_command_success_and_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _config_file(tmp_path)
    monkeypatch.setattr(
        "portlistener.cli.perform_check",
        lambda t: asyncio.sleep(0, result=CheckResult(t.name, True, 1.0, time.time())),
    )
    assert main(["--config", str(path), "check"]) == 0
    assert "OK" in capsys.readouterr().out

    monkeypatch.setattr(
        "portlistener.cli.perform_check",
        lambda t: asyncio.sleep(
            0,
            result=CheckResult.failure(
                t.name, 1.0, time.time(), ErrorCategory.REFUSED, "connection refused"
            ),
        ),
    )
    assert main(["--config", str(path), "check"]) == 1
    assert "FAIL" in capsys.readouterr().out


def test_status_and_history_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from portlistener.history import HistoryStore
    from portlistener.state import HealthState, TargetState

    path = _config_file(tmp_path)
    db = tmp_path / "history.sqlite3"
    state = TargetState(name="Local TCP", state=HealthState.DEGRADED, consecutive_failures=2, last_check=time.time())
    with HistoryStore(db) as store:
        store.record_check(CheckResult.failure("Local TCP", 1.0, time.time(), ErrorCategory.TIMEOUT, "timeout"), state)
    assert main(["--config", str(path), "status"]) == 0
    out = capsys.readouterr().out
    assert "DEGRADED" in out and "stopped" in out
    assert main(["--config", str(path), "history"]) == 0
    assert "timeout" in capsys.readouterr().out
    assert main(["--config", str(path), "history", "--events"]) == 0


def test_logs_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _config_file(tmp_path)
    log = tmp_path / "portlistener.log"
    log.write_text("line1\nline2\nline3\n", encoding="utf-8")
    assert main(["--config", str(path), "logs", "-n", "2"]) == 0
    out = capsys.readouterr().out
    assert "line2" in out and "line3" in out and "line1" not in out


def test_stop_when_not_running(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _config_file(tmp_path)
    assert main(["--config", str(path), "stop"]) == 0
    assert "not running" in capsys.readouterr().out


def test_dry_run_shorthand_invokes_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, object] = {}
    from portlistener import cli

    def fake_cmd_start(args):
        captured["dry_run"] = args.dry_run
        return 0

    monkeypatch.setattr(cli, "cmd_start", fake_cmd_start)
    assert main(["--dry-run"]) == 0
    assert captured["dry_run"] is True


def test_invalid_arguments_exit_code() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["nonexistent-command"])
    assert exc.value.code == 2


def test_start_dry_run_short_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start foreground dry-run and stop it cleanly via stop_event."""
    from portlistener import cli

    path = _config_file(tmp_path)

    async def fake_run(self):
        self.stop_event.set()
        await self.shutdown()

    monkeypatch.setattr(cli.MonitorEngine, "run", fake_run)
    assert main(["--config", str(path), "start", "--dry-run"]) == 0
