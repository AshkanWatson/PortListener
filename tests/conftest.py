"""Shared fixtures for the PortListener test suite."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from portlistener.config import Config, load_config
from portlistener.recovery import CommandResult, PrivilegedExecutor


def base_config_dict() -> dict[str, Any]:
    return {
        "monitoring": {
            "interval": 1,
            "timeout": 1,
            "failure_threshold": 3,
            "recovery_cooldown": 10,
        },
        "history": {"enabled": False},
        "logging": {"console": False, "file": "/nonexistent/portlistener.log"},
        "recovery": {
            "enabled": True,
            "max_attempts": 3,
            "attempts_window": 900,
            "cooldown": 10,
            "command_timeout": 5,
            "reboot": {"enabled": False},
        },
        "targets": [
            {
                "name": "Local TCP",
                "host": "127.0.0.1",
                "port": 12345,
                "protocol": "tcp",
                "enabled": True,
            }
        ],
    }


def write_yaml(path: Path, data: dict[str, Any] | str) -> Path:
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        import yaml

        path.write_text(yaml.safe_dump(data), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)
    return path


def make_config(tmp_path: Path, overrides: dict[str, Any] | None = None) -> Config:
    import copy

    data = copy.deepcopy(base_config_dict())
    if overrides:
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key].update(value)
            else:
                data[key] = value
    path = write_yaml(tmp_path / "config.yaml", data)
    return load_config(path, env={}, check_permissions=False)


class FakeExecutor(PrivilegedExecutor):
    """Records calls and returns scripted results without touching the OS."""

    def __init__(self, results: list[CommandResult] | CommandResult | None = None) -> None:
        self.calls: list[tuple[tuple[str, ...], float]] = []
        self.results = results

    async def execute(self, argv: tuple[str, ...], timeout: float) -> CommandResult:
        self.calls.append((argv, timeout))
        if self.results is None:
            return CommandResult(returncode=0, stdout="active")
        if isinstance(self.results, list):
            return self.results.pop(0) if self.results else CommandResult(returncode=0)
        return self.results


@pytest.fixture
def fake_executor() -> FakeExecutor:
    return FakeExecutor()


@pytest.fixture
async def tcp_server():
    """Start a local TCP echo server; yields its bound port."""
    server = await asyncio.start_server(lambda r, w: w.drain(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield port


@pytest.fixture
async def http_server():
    """Start a configurable local HTTP/1.1 server; yields (port, state)."""
    state = {"status": 200, "body": b'{"status":"ok"}', "delay": 0.0, "requests": 0}

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        state["requests"] += 1
        try:
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
        except (TimeoutError, asyncio.IncompleteReadError):
            pass
        if state["delay"]:
            await asyncio.sleep(state["delay"])
        body = state["body"].encode() if isinstance(state["body"], str) else state["body"]
        response = (
            f"HTTP/1.1 {state['status']} Test\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(response)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield port, state
