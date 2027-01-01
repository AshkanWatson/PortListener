"""Network health-check tests (TCP, HTTP, HTTPS, DNS, timeouts, concurrency, IPv6)."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import socket
import ssl
from pathlib import Path

import pytest

from portlistener.config import TargetConfig
from portlistener.health_checks import ErrorCategory, perform_check


def _target(tmp_path: Path, port: int, **kwargs: object) -> TargetConfig:
    data = {
        "name": "Test Target",
        "host": "127.0.0.1",
        "port": port,
        "protocol": "tcp",
        "enabled": True,
    }
    data.update(kwargs)
    import yaml

    from portlistener.config import load_config

    path = tmp_path / "single.yaml"
    path.write_text(yaml.safe_dump({"targets": [data]}), encoding="utf-8")

    return load_config(path, env={}, check_permissions=False).targets[0]


async def test_successful_tcp_connection(tmp_path: Path, tcp_server: int) -> None:
    result = await perform_check(_target(tmp_path, tcp_server))
    assert result.ok is True
    assert result.error_kind == ErrorCategory.NONE
    assert result.latency_ms >= 0


async def test_failed_tcp_connection_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(*args: object, **kwargs: object) -> None:
        raise ConnectionRefusedError(10061, "connection refused")

    monkeypatch.setattr("portlistener.health_checks._open_connection", refuse)
    result = await perform_check(_target(tmp_path, 443, timeout=0.5))
    assert result.ok is False
    assert result.error_kind == ErrorCategory.REFUSED


async def test_failed_tcp_connection_unused_port(tmp_path: Path) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        unused = sock.getsockname()[1]
    result = await perform_check(_target(tmp_path, unused, timeout=0.5))
    assert result.ok is False
    assert result.error_kind in {ErrorCategory.REFUSED, ErrorCategory.TIMEOUT, ErrorCategory.UNEXPECTED}


async def test_connection_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def hang(*args: object, **kwargs: object) -> None:
        await asyncio.wait_for(asyncio.sleep(10), timeout=kwargs.get("timeout", 0.1))

    monkeypatch.setattr("portlistener.health_checks._open_connection", hang)
    result = await perform_check(_target(tmp_path, 443, timeout=0.1))
    assert result.ok is False
    assert result.error_kind == ErrorCategory.TIMEOUT


async def test_dns_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def gaierror(*args: object, **kwargs: object) -> None:
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", gaierror)
    target = _target(tmp_path, 443, host="nonexistent.invalid", timeout=0.5)
    result = await perform_check(target)
    assert result.ok is False
    assert result.error_kind == ErrorCategory.DNS


async def test_dns_failure_unresolvable_host(tmp_path: Path) -> None:
    target = _target(tmp_path, 443, host="nonexistent.invalid", timeout=0.5)
    result = await perform_check(target)
    assert result.ok is False
    assert result.error_kind in {ErrorCategory.DNS, ErrorCategory.TIMEOUT}


async def test_http_success(tmp_path: Path, http_server: tuple[int, dict[str, object]]) -> None:
    port, state = http_server
    state["body"] = b'{"health":"ok"}'
    target = _target(tmp_path, port, protocol="http", path="/health", response_contains="ok")
    result = await perform_check(target)
    assert result.ok is True
    assert state["requests"] >= 1


async def test_http_unexpected_status(tmp_path: Path, http_server: tuple[int, dict[str, object]]) -> None:
    port, state = http_server
    state["status"] = 503
    target = _target(tmp_path, port, protocol="http", expected_status=[200])
    result = await perform_check(target)
    assert result.ok is False
    assert result.error_kind == ErrorCategory.HTTP_STATUS
    assert "503" in result.error_message


async def test_http_unexpected_body(tmp_path: Path, http_server: tuple[int, dict[str, object]]) -> None:
    port, state = http_server
    state["body"] = b"maintenance"
    target = _target(tmp_path, port, protocol="http", response_contains="healthy")
    result = await perform_check(target)
    assert result.ok is False
    assert result.error_kind == ErrorCategory.HTTP_BODY


async def test_multiple_concurrent_targets(
    tmp_path: Path, http_server: tuple[int, dict[str, object]]
) -> None:
    port, state = http_server
    state["delay"] = 0.15
    targets = [
        _target(tmp_path, port, protocol="http", name="A"),
        _target(tmp_path, port, protocol="http", name="B"),
        _target(tmp_path, port, protocol="http", name="C"),
    ]
    results = await asyncio.gather(*(perform_check(t) for t in targets))
    assert all(r.ok for r in results)
    # Sequential checks would take >= 450ms; concurrent should stay well below.
    assert all(r.latency_ms < 400 for r in results)


async def test_ipv6_tcp_connection(tmp_path: Path) -> None:
    try:
        server = await asyncio.start_server(lambda r, w: w.drain(), "::1", 0)
    except OSError:
        pytest.skip("IPv6 loopback is unavailable in this environment")
    async with server:
        port = server.sockets[0].getsockname()[1]
        result = await perform_check(_target(tmp_path, port, host="::1"))
        assert result.ok is True
        assert result.error_kind == ErrorCategory.NONE


async def test_https_tls_verification(tmp_path: Path) -> None:
    try:
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        pytest.skip("cryptography not installed")

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=1))
        .not_valid_after(datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_file = tmp_path / "cert.pem"
    key_file = tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_file, key_file)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
    async with server:
        port = server.sockets[0].getsockname()[1]
        # Self-signed cert fails verification by default.
        strict = await perform_check(_target(tmp_path, port, protocol="https", tls_verify=True))
        assert strict.ok is False
        assert strict.error_kind == ErrorCategory.SSL
        permissive = await perform_check(
            _target(tmp_path, port, protocol="https", tls_verify=False, response_contains="ok")
        )
        assert permissive.ok is True
