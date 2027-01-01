"""Configuration loading, validation, and safe defaults for PortListener.

Configuration is YAML parsed with ``yaml.safe_load`` via a loader that rejects
duplicate keys. All fields are strictly validated before use so that malformed
or malicious configuration cannot reach the monitoring, recovery, or logging
engines.
"""

from __future__ import annotations

import ipaddress
import os
import posixpath
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path("/etc/portlistener/config.yaml")
MAX_CONFIG_BYTES = 1024 * 1024  # 1 MiB
MAX_TARGETS = 200
MAX_STRING_LENGTH = 1024
SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.?$"
)
ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
SHELL_META_RE = re.compile(r"[;|&$`<>]")
VALID_PROTOCOLS = frozenset({"tcp", "http", "https"})
VALID_STRATEGIES = frozenset({"none", "systemd", "command", "reboot"})
DEFAULT_REBOOT_COMMAND = ("/usr/bin/systemctl", "reboot")
DEFAULT_ALLOWED_EXECUTABLES = ("/usr/bin/systemctl",)
DEFAULT_LOG_FILE = Path("/var/log/portlistener/portlistener.log")
DEFAULT_HISTORY_PATH = Path("/var/lib/portlistener/history.sqlite3")
DEFAULT_SUDO_PATH = "/usr/bin/sudo"
DEFAULT_SYSTEMCTL_PATH = "/usr/bin/systemctl"
DEFAULT_RUNTIME_DIR = Path("/run/portlistener")
DEFAULT_TELEGRAM_API_URL = "https://api.telegram.org"


class ConfigError(Exception):
    """Raised when configuration cannot be loaded or fails validation."""

    def __init__(self, errors: str | list[str]) -> None:
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__("\n".join(self.errors))


class _StrictSafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys."""


def _construct_unique_mapping(
    loader: _StrictSafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


@dataclass(slots=True)
class MonitoringConfig:
    interval: float = 30.0
    timeout: float = 5.0
    failure_threshold: int = 3
    recovery_cooldown: float = 300.0


@dataclass(slots=True)
class LoggingConfig:
    level: str = "INFO"
    file: Path = DEFAULT_LOG_FILE
    max_bytes: int = 10 * 1024 * 1024
    backup_count: int = 5
    console: bool = True


@dataclass(slots=True)
class HistoryConfig:
    enabled: bool = True
    path: Path = DEFAULT_HISTORY_PATH
    retention_days: int = 30


@dataclass(slots=True)
class TelegramConfig:
    enabled: bool = False
    bot_token: str = ""
    chat_id: str = ""
    api_url: str = DEFAULT_TELEGRAM_API_URL
    timeout: float = 10.0


@dataclass(slots=True)
class NotificationConfig:
    cooldown: float = 300.0
    telegram: TelegramConfig = field(default_factory=TelegramConfig)


@dataclass(slots=True)
class SecurityConfig:
    allowed_executables: tuple[str, ...] = DEFAULT_ALLOWED_EXECUTABLES
    allowed_services: tuple[str, ...] = ()
    sudo_path: str = DEFAULT_SUDO_PATH
    systemctl_path: str = DEFAULT_SYSTEMCTL_PATH
    allow_direct_root: bool = False
    runtime_dir: Path = DEFAULT_RUNTIME_DIR


@dataclass(slots=True)
class RebootConfig:
    enabled: bool = False
    min_failures: int = 10
    min_recovery_attempts: int = 3
    cooldown: float = 3600.0
    max_attempts: int = 1
    require_service_recovery: bool = True
    command: tuple[str, ...] = DEFAULT_REBOOT_COMMAND


@dataclass(slots=True)
class GlobalRecoveryConfig:
    enabled: bool = True
    max_attempts: int = 3
    attempts_window: float = 900.0
    cooldown: float = 300.0
    command_timeout: float = 60.0
    reboot: RebootConfig = field(default_factory=RebootConfig)


@dataclass(slots=True)
class TargetRecoveryConfig:
    enabled: bool = True
    strategy: str = "none"
    service: str = ""
    command: tuple[str, ...] = ()
    timeout: float | None = None


@dataclass(slots=True)
class TargetConfig:
    name: str
    host: str
    port: int
    protocol: str = "tcp"
    enabled: bool = True
    interval: float | None = None
    timeout: float | None = None
    failure_threshold: int | None = None
    recovery_cooldown: float | None = None
    path: str = "/"
    expected_status: tuple[int, ...] = (200,)
    response_contains: str | None = None
    tls_verify: bool = True
    recovery: TargetRecoveryConfig = field(default_factory=TargetRecoveryConfig)

    @property
    def health_protocol(self) -> str:
        """HTTP/HTTPS targets use an HTTP probe; TCP targets use a raw socket."""
        return "http" if self.protocol in ("http", "https") else "tcp"

    @property
    def scheme(self) -> str:
        return "https" if self.protocol == "https" else "http"


@dataclass(slots=True)
class Config:
    monitoring: MonitoringConfig = field(default_factory=MonitoringConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    history: HistoryConfig = field(default_factory=HistoryConfig)
    notifications: NotificationConfig = field(default_factory=NotificationConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    recovery: GlobalRecoveryConfig = field(default_factory=GlobalRecoveryConfig)
    targets: list[TargetConfig] = field(default_factory=list)
    source_path: Path | None = None

    def enabled_targets(self) -> list[TargetConfig]:
        return [t for t in self.targets if t.enabled]

    def target_by_name(self, name: str) -> TargetConfig | None:
        for target in self.targets:
            if target.name == name:
                return target
        return None


class _Validator:
    """Collects all validation errors instead of failing on the first one."""

    def __init__(self, env: Mapping[str, str], config_path: Path | None) -> None:
        self.env = env
        self.config_path = config_path
        self.errors: list[str] = []
        self.explicit_secrets: list[str] = []

    def error(self, location: str, message: str) -> None:
        self.errors.append(f"{location}: {message}")

    def expand_env(self, value: str, location: str) -> str:
        """Expand ``${VAR}`` references using the supplied environment."""

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in self.env:
                self.error(location, f"environment variable {name!r} is not set")
                return ""
            return self.env[name]

        return ENV_VAR_RE.sub(replace, value)

    def as_dict(self, value: Any, location: str) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            self.error(location, "must be a mapping")
            return {}
        return value

    def as_list(self, value: Any, location: str) -> list[Any]:
        if not isinstance(value, list):
            self.error(location, "must be a list")
            return []
        return value

    def as_bool(self, value: Any, location: str, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        self.error(location, "must be true or false")
        return default

    def as_number(
        self,
        value: Any,
        location: str,
        default: float,
        minimum: float,
        maximum: float,
        *,
        integer: bool = False,
    ) -> float | int:
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            self.error(location, "must be a number")
            return default
        number = int(value) if integer else float(value)
        if not (minimum <= number <= maximum):
            self.error(location, f"must be between {minimum:g} and {maximum:g}")
            return default
        return number

    def as_required_number(
        self, value: Any, location: str, minimum: float, maximum: float, *, integer: bool = True
    ) -> int | float:
        """Like :meth:`as_number` but fails when the field is missing or out of range."""
        if value is None:
            self.error(location, "is required")
            return 0 if integer else 0.0
        return self.as_number(value, location, 0 if integer else 0.0, minimum, maximum, integer=integer)

    def as_string(
        self,
        value: Any,
        location: str,
        default: str = "",
        *,
        max_length: int = MAX_STRING_LENGTH,
        allow_empty: bool = True,
        expand: bool = True,
    ) -> str:
        if value is None:
            return default
        if not isinstance(value, str):
            self.error(location, "must be a string")
            return default
        result = self.expand_env(value, location) if expand else value
        if CONTROL_CHARS_RE.search(result) or "\n" in result or "\r" in result:
            self.error(location, "contains forbidden control characters")
            return default
        if len(result) > max_length:
            self.error(location, f"must be at most {max_length} characters")
            return default
        if not allow_empty and not result.strip():
            self.error(location, "must not be empty")
            return default
        return result

    def as_path(self, value: Any, location: str, default: Path) -> Path:
        text = self.as_string(value, location, str(default), max_length=4096)
        return Path(text) if text else default

    def as_command(
        self,
        value: Any,
        location: str,
        *,
        allowed_executables: tuple[str, ...] | None = None,
    ) -> tuple[str, ...]:
        items = self.as_list(value, location)
        if not items:
            self.error(location, "must be a non-empty list of arguments")
            return ()
        command: list[str] = []
        for index, item in enumerate(items):
            arg = self.as_string(
                item,
                f"{location}[{index}]",
                allow_empty=False,
                max_length=1024,
            )
            if not arg:
                return ()
            if SHELL_META_RE.search(arg):
                self.error(f"{location}[{index}]", "contains forbidden shell metacharacters")
                return ()
            command.append(arg)
        executable = command[0]
        if not posixpath.isabs(executable):
            self.error(location, "executable must be an absolute path")
            return ()
        if allowed_executables is not None:
            normalized = tuple(posixpath.normpath(p) for p in allowed_executables)
            if posixpath.normpath(executable) not in normalized:
                self.error(
                    location,
                    f"executable {executable!r} is not in security.allowed_executables",
                )
                return ()
        return tuple(command)


def _is_valid_host(host: str) -> bool:
    if len(host) > 253 or not host or any(c.isspace() for c in host):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return bool(HOSTNAME_RE.match(host))


def _check_config_permissions(path: Path, errors: list[str]) -> bool:
    """Check that the configuration file is not writable by group/others.

    Returns True when inline secrets are safe to accept (file is not world-readable).
    """
    try:
        info = path.stat()
    except OSError as exc:
        errors.append(f"config: cannot stat {path}: {exc.strerror}")
        return False
    if not stat.S_ISREG(info.st_mode):
        errors.append(f"config: {path} must be a regular file")
        return False
    if os.name == "posix":
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o022:
            errors.append(
                f"config: {path} is group/world writable (mode {mode:04o}); "
                "use chmod 0640 or 0600"
            )
        return not bool(mode & 0o004)
    return True


def load_config(
    path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    *,
    check_permissions: bool = True,
) -> Config:
    """Load and validate a YAML configuration file.

    Args:
        path: Config path; defaults to ``PORTLISTENER_CONFIG`` or ``/etc/portlistener/config.yaml``.
        env: Environment mapping used for ``${VAR}`` expansion and secret overrides.
        check_permissions: Enforce POSIX permission checks (disable only for tests on temp files).

    Raises:
        ConfigError: With a list of all validation errors found.
    """
    env = os.environ if env is None else env
    if path is None:
        path = Path(env.get("PORTLISTENER_CONFIG", str(DEFAULT_CONFIG_PATH)))
    config_path = Path(path)
    v = _Validator(env, config_path)
    errors = v.errors

    try:
        size = config_path.stat().st_size
    except OSError as exc:
        raise ConfigError(f"config: cannot read {config_path}: {exc.strerror}") from exc
    if size > MAX_CONFIG_BYTES:
        raise ConfigError(f"config: file exceeds maximum size of {MAX_CONFIG_BYTES} bytes")

    secrets_safe = True
    if check_permissions:
        secrets_safe = _check_config_permissions(config_path, errors)

    try:
        raw_text = config_path.read_text(encoding="utf-8")
        # _StrictSafeLoader subclasses yaml.SafeLoader and additionally rejects duplicate keys.
        raw = yaml.load(raw_text, Loader=_StrictSafeLoader)  # nosec B506
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"config: cannot read {config_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"config: invalid YAML in {config_path}: {exc}") from exc

    if raw is None:
        raw = {}
    root = v.as_dict(raw, "config")
    if not root:
        v.error("config", "must be a non-empty YAML mapping")

    mon = v.as_dict(root.get("monitoring"), "monitoring")
    monitoring = MonitoringConfig(
        interval=float(v.as_number(mon.get("interval"), "monitoring.interval", 30, 1, 86400)),
        timeout=float(v.as_number(mon.get("timeout"), "monitoring.timeout", 5, 0.1, 300)),
        failure_threshold=int(
            v.as_number(mon.get("failure_threshold"), "monitoring.failure_threshold", 3, 1, 100, integer=True)
        ),
        recovery_cooldown=float(
            v.as_number(mon.get("recovery_cooldown"), "monitoring.recovery_cooldown", 300, 0, 86400 * 30)
        ),
    )

    log = v.as_dict(root.get("logging"), "logging")
    level_name = v.as_string(log.get("level"), "logging.level", "INFO", max_length=20).upper()
    if level_name not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        v.error("logging.level", "must be DEBUG, INFO, WARNING, ERROR, or CRITICAL")
        level_name = "INFO"
    logging_cfg = LoggingConfig(
        level=level_name,
        file=v.as_path(log.get("file"), "logging.file", DEFAULT_LOG_FILE),
        max_bytes=int(v.as_number(log.get("max_bytes"), "logging.max_bytes", 10 * 1024 * 1024, 1024, 1024**3, integer=True)),
        backup_count=int(v.as_number(log.get("backup_count"), "logging.backup_count", 5, 0, 100, integer=True)),
        console=v.as_bool(log.get("console"), "logging.console", True),
    )

    hist = v.as_dict(root.get("history"), "history")
    history_cfg = HistoryConfig(
        enabled=v.as_bool(hist.get("enabled"), "history.enabled", True),
        path=v.as_path(hist.get("path"), "history.path", DEFAULT_HISTORY_PATH),
        retention_days=int(v.as_number(hist.get("retention_days"), "history.retention_days", 30, 1, 3650, integer=True)),
    )

    sec = v.as_dict(root.get("security"), "security")
    raw_executables = v.as_list(
        sec.get("allowed_executables", ["/usr/bin/systemctl"]), "security.allowed_executables"
    )
    executables: list[str] = []
    for i, item in enumerate(raw_executables):
        if not isinstance(item, str) or not posixpath.isabs(item):
            v.error(f"security.allowed_executables[{i}]", "must be an absolute executable path")
            continue
        text = v.as_string(item, f"security.allowed_executables[{i}]", max_length=4096, allow_empty=False)
        if text and text not in executables:
            executables.append(text)
    allowed_executables = tuple(executables)
    allowed_services = tuple(
        v.as_string(item, f"security.allowed_services[{i}]", max_length=128, allow_empty=False)
        for i, item in enumerate(v.as_list(sec.get("allowed_services", []), "security.allowed_services"))
    )
    for i, svc in enumerate(allowed_services):
        if not SERVICE_NAME_RE.match(svc):
            v.error(f"security.allowed_services[{i}]", "invalid service name")
    security_cfg = SecurityConfig(
        allowed_executables=allowed_executables or ("/usr/bin/systemctl",),
        allowed_services=allowed_services,
        sudo_path=v.as_string(sec.get("sudo_path"), "security.sudo_path", DEFAULT_SUDO_PATH, max_length=4096, allow_empty=False),
        systemctl_path=v.as_string(sec.get("systemctl_path"), "security.systemctl_path", DEFAULT_SYSTEMCTL_PATH, max_length=4096, allow_empty=False),
        allow_direct_root=v.as_bool(sec.get("allow_direct_root"), "security.allow_direct_root", False),
        runtime_dir=v.as_path(sec.get("runtime_dir"), "security.runtime_dir", DEFAULT_RUNTIME_DIR),
    )

    rec = v.as_dict(root.get("recovery"), "recovery")
    reboot_raw = v.as_dict(rec.get("reboot"), "recovery.reboot")
    reboot_cmd = v.as_command(
        reboot_raw.get("command", list(DEFAULT_REBOOT_COMMAND)),
        "recovery.reboot.command",
    )
    reboot_cfg = RebootConfig(
        enabled=v.as_bool(reboot_raw.get("enabled"), "recovery.reboot.enabled", False),
        min_failures=int(v.as_number(reboot_raw.get("min_failures"), "recovery.reboot.min_failures", 10, 2, 1000, integer=True)),
        min_recovery_attempts=int(v.as_number(reboot_raw.get("min_recovery_attempts"), "recovery.reboot.min_recovery_attempts", 3, 1, 100, integer=True)),
        cooldown=float(v.as_number(reboot_raw.get("cooldown"), "recovery.reboot.cooldown", 3600, 60, 86400 * 30)),
        max_attempts=int(v.as_number(reboot_raw.get("max_attempts"), "recovery.reboot.max_attempts", 1, 1, 10, integer=True)),
        require_service_recovery=v.as_bool(
            reboot_raw.get("require_service_recovery"), "recovery.reboot.require_service_recovery", True
        ),
        command=reboot_cmd or DEFAULT_REBOOT_COMMAND,
    )
    global_recovery = GlobalRecoveryConfig(
        enabled=v.as_bool(rec.get("enabled"), "recovery.enabled", True),
        max_attempts=int(v.as_number(rec.get("max_attempts"), "recovery.max_attempts", 3, 1, 20, integer=True)),
        attempts_window=float(v.as_number(rec.get("attempts_window"), "recovery.attempts_window", 900, 1, 86400 * 30)),
        cooldown=float(v.as_number(rec.get("cooldown"), "recovery.cooldown", 300, 0, 86400 * 30)),
        command_timeout=float(v.as_number(rec.get("command_timeout"), "recovery.command_timeout", 60, 1, 3600)),
        reboot=reboot_cfg,
    )

    notif = v.as_dict(root.get("notifications"), "notifications")
    tg = v.as_dict(notif.get("telegram"), "notifications.telegram")
    tg_enabled = v.as_bool(tg.get("enabled"), "notifications.telegram.enabled", False)
    tg_token = v.as_string(tg.get("bot_token"), "notifications.telegram.bot_token", "", max_length=256)
    tg_chat_id = v.as_string(tg.get("chat_id"), "notifications.telegram.chat_id", "", max_length=64)
    token_env_name = v.as_string(
        tg.get("bot_token_env"), "notifications.telegram.bot_token_env",
        "PORTLISTENER_TELEGRAM_BOT_TOKEN", max_length=64, allow_empty=False
    )
    chat_env_name = v.as_string(
        tg.get("chat_id_env"), "notifications.telegram.chat_id_env",
        "PORTLISTENER_TELEGRAM_CHAT_ID", max_length=64, allow_empty=False
    )
    # Explicit environment overrides take precedence over file values.
    tg_token = env.get("PORTLISTENER_TELEGRAM_BOT_TOKEN", "") or tg_token
    tg_chat_id = env.get("PORTLISTENER_TELEGRAM_CHAT_ID", "") or tg_chat_id
    if not tg_token and token_env_name:
        tg_token = env.get(token_env_name, "")
    if not tg_chat_id and chat_env_name:
        tg_chat_id = env.get(chat_env_name, "")
    if (tg.get("bot_token") or tg.get("chat_id")) and not secrets_safe:
        v.error(
            "notifications.telegram",
            "inline credentials are forbidden in a world-readable config file; "
            "use environment variables and chmod 0640",
        )
        v.explicit_secrets.append("telegram")
    if tg_enabled and not tg_token:
        v.error("notifications.telegram", f"enabled but no bot token found (set {token_env_name})")
    if tg_enabled and not tg_chat_id:
        v.error("notifications.telegram", f"enabled but no chat ID found (set {chat_env_name})")
    if tg_token and not re.match(r"^[0-9]{6,}:[A-Za-z0-9_-]{20,}$", tg_token):
        v.error("notifications.telegram.bot_token", "does not look like a valid Telegram bot token")
    if tg_chat_id and not re.match(r"^-?[0-9]{1,20}$|^@[A-Za-z0-9_]{5,32}$", tg_chat_id):
        v.error("notifications.telegram.chat_id", "must be a numeric chat ID or @channel username")
    api_url = v.as_string(tg.get("api_url"), "notifications.telegram.api_url", DEFAULT_TELEGRAM_API_URL, max_length=256)
    if api_url and not api_url.startswith("https://"):
        v.error("notifications.telegram.api_url", "must use https://")
    notifications_cfg = NotificationConfig(
        cooldown=float(v.as_number(notif.get("cooldown"), "notifications.cooldown", 300, 0, 86400 * 30)),
        telegram=TelegramConfig(
            enabled=tg_enabled,
            bot_token=tg_token,
            chat_id=tg_chat_id,
            api_url=api_url.rstrip("/") or DEFAULT_TELEGRAM_API_URL,
            timeout=float(v.as_number(tg.get("timeout"), "notifications.telegram.timeout", 10, 1, 60)),
        ),
    )

    targets: list[TargetConfig] = []
    seen_names: set[str] = set()
    raw_targets = v.as_list(root.get("targets"), "targets")
    if not raw_targets:
        v.error("targets", "at least one target must be configured")
    if len(raw_targets) > MAX_TARGETS:
        v.error("targets", f"at most {MAX_TARGETS} targets are allowed")
    for idx, raw_target in enumerate(raw_targets[:MAX_TARGETS]):
        loc = f"targets[{idx}]"
        item = v.as_dict(raw_target, loc)
        name = v.as_string(item.get("name"), f"{loc}.name", max_length=128, allow_empty=False)
        if name in seen_names:
            v.error(f"{loc}.name", f"duplicate target name {name!r}")
        elif name:
            seen_names.add(name)
        host = v.as_string(item.get("host"), f"{loc}.host", max_length=253, allow_empty=False)
        if host and not _is_valid_host(host):
            v.error(f"{loc}.host", "must be a valid IP address (IPv4/IPv6) or hostname")
        port = int(v.as_required_number(item.get("port"), f"{loc}.port", 1, 65535))
        protocol = v.as_string(item.get("protocol"), f"{loc}.protocol", "tcp", max_length=16, allow_empty=False).lower()
        if protocol and protocol not in VALID_PROTOCOLS:
            v.error(f"{loc}.protocol", f"must be one of {', '.join(sorted(VALID_PROTOCOLS))}")
        path = v.as_string(item.get("path"), f"{loc}.path", "/", max_length=1024, allow_empty=False)
        if path and not path.startswith("/"):
            v.error(f"{loc}.path", "HTTP path must start with '/'")
        raw_status = item.get("expected_status", [200])
        if isinstance(raw_status, list):
            expected_status: tuple[int, ...] = ()
            for s_idx, status in enumerate(raw_status):
                if isinstance(status, bool) or not isinstance(status, int) or not (100 <= status <= 599):
                    v.error(f"{loc}.expected_status[{s_idx}]", "must be an integer HTTP status 100-599")
                else:
                    expected_status += (status,)
            if not expected_status:
                v.error(f"{loc}.expected_status", "must contain at least one status code")
        else:
            v.error(f"{loc}.expected_status", "must be a list of integers")
            expected_status = (200,)
        response_contains = item.get("response_contains")
        if response_contains is not None:
            response_contains = v.as_string(
                response_contains, f"{loc}.response_contains", max_length=1024, allow_empty=False
            )
        interval = item.get("interval")
        timeout = item.get("timeout")
        failure_threshold = item.get("failure_threshold")
        recovery_cooldown = item.get("recovery_cooldown")
        if interval is not None:
            interval = float(v.as_number(interval, f"{loc}.interval", 30, 1, 86400))
        if timeout is not None:
            timeout = float(v.as_number(timeout, f"{loc}.timeout", 5, 0.1, 300))
        if failure_threshold is not None:
            failure_threshold = int(v.as_number(failure_threshold, f"{loc}.failure_threshold", 3, 1, 100, integer=True))
        if recovery_cooldown is not None:
            recovery_cooldown = float(v.as_number(recovery_cooldown, f"{loc}.recovery_cooldown", 300, 0, 86400 * 30))

        tr = v.as_dict(item.get("recovery"), f"{loc}.recovery")
        strategy = v.as_string(tr.get("strategy"), f"{loc}.recovery.strategy", "none", max_length=32).lower()
        if strategy and strategy not in VALID_STRATEGIES:
            v.error(f"{loc}.recovery.strategy", f"must be one of {', '.join(sorted(VALID_STRATEGIES))}")
        service = v.as_string(tr.get("service"), f"{loc}.recovery.service", "", max_length=128)
        if service and not SERVICE_NAME_RE.match(service):
            v.error(f"{loc}.recovery.service", "invalid systemd service name")
        if security_cfg.allowed_services and service and service not in security_cfg.allowed_services:
            v.error(f"{loc}.recovery.service", f"service {service!r} is not in security.allowed_services")
        command = ()
        if "command" in tr:
            command = v.as_command(
                tr.get("command"),
                f"{loc}.recovery.command",
                allowed_executables=security_cfg.allowed_executables,
            )
        if strategy == "systemd" and not service:
            v.error(f"{loc}.recovery.service", "required when strategy is 'systemd'")
        if strategy == "command" and not command:
            v.error(f"{loc}.recovery.command", "required non-empty command list when strategy is 'command'")
        rec_timeout = tr.get("timeout")
        if rec_timeout is not None:
            rec_timeout = float(v.as_number(rec_timeout, f"{loc}.recovery.timeout", 60, 1, 3600))
        target_recovery = TargetRecoveryConfig(
            enabled=v.as_bool(tr.get("enabled"), f"{loc}.recovery.enabled", True),
            strategy=strategy,
            service=service,
            command=command,
            timeout=rec_timeout,
        )
        if strategy == "reboot" and not reboot_cfg.enabled:
            v.error(f"{loc}.recovery.strategy", "strategy 'reboot' requires recovery.reboot.enabled: true")

        targets.append(
            TargetConfig(
                name=name,
                host=host,
                port=port,
                protocol=protocol,
                enabled=v.as_bool(item.get("enabled"), f"{loc}.enabled", True),
                interval=interval,
                timeout=timeout,
                failure_threshold=failure_threshold,
                recovery_cooldown=recovery_cooldown,
                path=path,
                expected_status=expected_status,
                response_contains=response_contains,
                tls_verify=v.as_bool(item.get("tls_verify"), f"{loc}.tls_verify", True),
                recovery=target_recovery,
            )
        )

    if errors:
        raise ConfigError(errors)

    return Config(
        monitoring=monitoring,
        logging=logging_cfg,
        history=history_cfg,
        notifications=notifications_cfg,
        security=security_cfg,
        recovery=global_recovery,
        targets=targets,
        source_path=config_path,
    )


def validate_config_file(
    path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    *,
    check_permissions: bool = True,
) -> None:
    """Validate a config file; raises ConfigError with all errors found."""
    load_config(path, env, check_permissions=check_permissions)
