"""Configuration loading and validation tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from portlistener.config import ConfigError, load_config, validate_config_file
from tests.conftest import base_config_dict, write_yaml


def test_valid_yaml_loads(tmp_path: Path) -> None:
    path = write_yaml(tmp_path / "config.yaml", base_config_dict())
    cfg = load_config(path, env={}, check_permissions=False)
    assert len(cfg.targets) == 1
    assert cfg.targets[0].name == "Local TCP"
    assert cfg.monitoring.failure_threshold == 3
    assert cfg.recovery.reboot.enabled is False


def test_example_config_is_valid() -> None:
    example = Path(__file__).resolve().parent.parent / "config" / "example.yaml"
    cfg = load_config(example, env={}, check_permissions=False)
    assert len(cfg.targets) >= 2
    assert cfg.targets[0].name == "VPN Server"


def test_invalid_yaml(tmp_path: Path) -> None:
    path = write_yaml(tmp_path / "bad.yaml", "targets: [unclosed\n")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(path, env={}, check_permissions=False)


def test_duplicate_keys_rejected(tmp_path: Path) -> None:
    path = write_yaml(tmp_path / "dup.yaml", "monitoring:\n  interval: 10\n  interval: 20\n")
    with pytest.raises(ConfigError, match="duplicate key"):
        load_config(path, env={}, check_permissions=False)


def test_missing_configuration(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "does-not-exist.yaml", env={}, check_permissions=False)


@pytest.mark.parametrize(
    "field_name,bad_value",
    [
        ("name", ""),
        ("host", ""),
        ("port", 0),
        ("port", 65536),
        ("port", "443"),
        ("protocol", "udp"),
        ("host", "evil.com; rm -rf /"),
    ],
)
def test_missing_or_invalid_target_fields(tmp_path: Path, field_name: str, bad_value: object) -> None:
    data = base_config_dict()
    data["targets"][0][field_name] = bad_value
    with pytest.raises(ConfigError) as exc:
        load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)
    assert "targets[0]" in str(exc.value)


def test_missing_required_port_reports_error(tmp_path: Path) -> None:
    data = base_config_dict()
    del data["targets"][0]["port"]
    with pytest.raises(ConfigError, match="targets\\[0\\]\\.port"):
        load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)


@pytest.mark.parametrize(
    "recovery",
    [
        {"strategy": "systemd"},
        {"strategy": "systemd", "service": "bad;service"},
        {"strategy": "command", "command": "/bin/sh -c reboot"},
        {"strategy": "command", "command": ["systemctl", "restart", "nginx"]},
        {"strategy": "command", "command": ["/bin/sh", "-c", "id"]},
        {"strategy": "invalid"},
    ],
)
def test_invalid_recovery_configuration(tmp_path: Path, recovery: dict[str, object]) -> None:
    data = base_config_dict()
    data["targets"][0]["recovery"] = recovery
    with pytest.raises(ConfigError) as exc:
        load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)
    assert "recovery" in str(exc.value)


def test_reboot_strategy_requires_reboot_enabled(tmp_path: Path) -> None:
    data = base_config_dict()
    data["targets"][0]["recovery"] = {"strategy": "reboot"}
    with pytest.raises(ConfigError, match="recovery.reboot.enabled"):
        load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)


def test_allowed_services_enforcement(tmp_path: Path) -> None:
    data = base_config_dict()
    data["security"] = {"allowed_services": ["nginx.service"]}
    data["targets"][0]["recovery"] = {"strategy": "systemd", "service": "sshd"}
    with pytest.raises(ConfigError, match="allowed_services"):
        load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)


def test_multiple_validation_errors_aggregated(tmp_path: Path) -> None:
    data = base_config_dict()
    data["targets"].append({"name": "Bad", "host": "bad host!", "port": 99999})
    with pytest.raises(ConfigError) as exc:
        load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)
    assert len(exc.value.errors) >= 2


def test_env_expansion_and_secrets_from_environment(tmp_path: Path) -> None:
    data = base_config_dict()
    data["notifications"] = {
        "telegram": {"enabled": True, "chat_id": "${TEST_CHAT_ID}"}
    }
    path = write_yaml(tmp_path / "c.yaml", data)
    env = {
        "PORTLISTENER_TELEGRAM_BOT_TOKEN": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij",
        "TEST_CHAT_ID": "-1001234567890",
    }
    cfg = load_config(path, env=env, check_permissions=False)
    assert cfg.notifications.telegram.bot_token == env["PORTLISTENER_TELEGRAM_BOT_TOKEN"]
    assert cfg.notifications.telegram.chat_id == "-1001234567890"


def test_missing_env_var_reports_error(tmp_path: Path) -> None:
    data = base_config_dict()
    data["notifications"] = {"telegram": {"chat_id": "${MISSING_CHAT_VAR}"}}
    with pytest.raises(ConfigError, match="MISSING_CHAT_VAR"):
        load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission checks")
def test_world_writable_config_rejected(tmp_path: Path) -> None:
    path = write_yaml(tmp_path / "c.yaml", base_config_dict())
    os.chmod(path, 0o666)
    with pytest.raises(ConfigError, match="group/world writable"):
        validate_config_file(path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission checks")
def test_inline_credentials_in_world_readable_config_rejected(tmp_path: Path) -> None:
    data = base_config_dict()
    data["notifications"] = {
        "telegram": {
            "enabled": True,
            "bot_token": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij",
            "chat_id": "-1001234567890",
        }
    }
    path = write_yaml(tmp_path / "c.yaml", data)
    os.chmod(path, 0o644)
    with pytest.raises(ConfigError, match="world-readable"):
        load_config(path, env={}, check_permissions=True)


def test_yaml_python_tag_abuse_rejected(tmp_path: Path) -> None:
    payload = "!!python/object/apply:os.system ['echo pwned']\n"
    with pytest.raises(ConfigError, match="invalid YAML|could not determine a constructor"):
        load_config(write_yaml(tmp_path / "evil.yaml", payload), env={}, check_permissions=False)


def test_config_size_limit(tmp_path: Path) -> None:
    path = tmp_path / "huge.yaml"
    path.write_bytes(b"# " + b"a" * (1024 * 1024 + 10))
    with pytest.raises(ConfigError, match="exceeds maximum size"):
        load_config(path, env={}, check_permissions=False)


def test_invalid_expected_status_and_intervals(tmp_path: Path) -> None:
    data = base_config_dict()
    data["targets"][0]["expected_status"] = [99, 700]
    data["targets"][0]["interval"] = 0
    data["monitoring"]["failure_threshold"] = 0
    with pytest.raises(ConfigError) as exc:
        load_config(write_yaml(tmp_path / "c.yaml", data), env={}, check_permissions=False)
    assert "expected_status" in str(exc.value)
    assert "interval" in str(exc.value)
    assert "failure_threshold" in str(exc.value)
