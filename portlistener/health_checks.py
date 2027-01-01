"""Asynchronous TCP, HTTP, and HTTPS health checks.

Uses only the Python standard library: ``asyncio.open_connection``, ``ssl``, and
``socket.getaddrinfo``. Checks are strictly bounded by timeouts and read limits so
a misbehaving endpoint cannot exhaust application resources.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .config import TargetConfig

MAX_RESPONSE_BYTES = 64 * 1024
MAX_HTTP_HEADERS_BYTES = 16 * 1024
DEFAULT_TIMEOUT = 5.0


class ErrorCategory(str, Enum):
    """Classification of probe failures for reporting and failure detection."""

    NONE = "none"
    DNS = "dns"
    TIMEOUT = "timeout"
    REFUSED = "refused"
    SSL = "ssl"
    HTTP_STATUS = "http_status"
    HTTP_BODY = "http_body"
    PROTOCOL = "protocol"
    UNEXPECTED = "unexpected"

    @property
    def is_transient(self) -> bool:
        """True for network-level errors that are often temporary."""
        return self in {ErrorCategory.DNS, ErrorCategory.TIMEOUT, ErrorCategory.REFUSED, ErrorCategory.UNEXPECTED}


@dataclass(slots=True)
class CheckResult:
    """Outcome of a single health probe."""

    target: str
    ok: bool
    latency_ms: float
    checked_at: float
    error_kind: ErrorCategory = ErrorCategory.NONE
    error_message: str = ""
    http_status: int | None = None
    resolved_address: str = ""

    @classmethod
    def failure(
        cls,
        target: str,
        latency_ms: float,
        checked_at: float,
        kind: ErrorCategory,
        message: str,
        *,
        http_status: int | None = None,
        resolved_address: str = "",
    ) -> CheckResult:
        return cls(
            target=target,
            ok=False,
            latency_ms=latency_ms,
            checked_at=checked_at,
            error_kind=kind,
            error_message=message,
            http_status=http_status,
            resolved_address=resolved_address,
        )


def _sanitize_error(message: str) -> str:
    """Remove control characters to prevent log/notification injection."""
    return "".join(ch if ch.isprintable() else " " for ch in message).strip()[:512]


def _host_header(host: str, port: int) -> str:
    try:
        ipaddress.ip_address(host)
        formatted = f"[{host}]" if ":" in host else host
    except ValueError:
        formatted = host.rstrip(".")
    if (host.startswith("[") and host.endswith("]")):
        formatted = host
    default_port = 443 if port == 443 else 80
    return formatted if port == default_port else f"{formatted}:{port}"


async def _resolve(host: str, port: int, timeout: float) -> list[tuple[Any, ...]]:
    """Resolve a hostname to IPv4/IPv6 socket addresses with a hard timeout."""
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, family=0, type=socket.SOCK_STREAM),
            timeout=timeout,
        )
    except TimeoutError as exc:
        raise TimeoutError(f"DNS resolution timed out for {host}") from exc
    except socket.gaierror as exc:
        raise LookupError(f"DNS resolution failed for {host}: {exc.strerror or exc}") from exc
    if not infos:
        raise LookupError(f"DNS resolution returned no addresses for {host}")
    return infos


async def _open_connection(
    host: str,
    port: int,
    timeout: float,
    *,
    tls: bool = False,
    tls_verify: bool = True,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, str]:
    """Connect to the first reachable resolved address (IPv4 or IPv6)."""
    infos = await _resolve(host, port, max(timeout, 0.1))
    last_error: Exception | None = None
    for family, socktype, proto, _, sockaddr in infos:
        ssl_ctx: ssl.SSLContext | None = None
        server_hostname: str | None = None
        if tls:
            if tls_verify:
                ssl_ctx = ssl.create_default_context()
            else:
                # Explicitly opted out by target.tls_verify: false.
                ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # nosec B323
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE
            try:
                ipaddress.ip_address(host)
                # For IP literals, leave SNI unset; certificate IP SANs are still checked
                # by the default context when check_hostname=True.
                server_hostname = None
            except ValueError:
                server_hostname = host.rstrip(".")
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    host=sockaddr[0],
                    port=port,
                    family=family,
                    proto=proto,
                    ssl=ssl_ctx,
                    server_hostname=server_hostname,
                ),
                timeout=timeout,
            )
            return reader, writer, str(sockaddr[0])
        except (TimeoutError, OSError, ssl.SSLError) as exc:
            last_error = exc
            if writer is not None:
                await _close_writer(writer)
    if isinstance(last_error, asyncio.TimeoutError):
        raise TimeoutError(f"connection timed out after {timeout:g}s") from last_error
    if isinstance(last_error, ssl.SSLError):
        raise last_error
    if isinstance(last_error, ConnectionRefusedError):
        raise last_error
    raise OSError(str(last_error) if last_error else "connection failed")


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
    except (TimeoutError, OSError, RuntimeError):
        pass


def _classify_connection_error(exc: Exception) -> tuple[ErrorCategory, str]:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return ErrorCategory.TIMEOUT, _sanitize_error(str(exc))
    if isinstance(exc, LookupError):
        return ErrorCategory.DNS, _sanitize_error(str(exc))
    if isinstance(exc, ssl.SSLError):
        return ErrorCategory.SSL, _sanitize_error(str(exc))
    if isinstance(exc, ConnectionRefusedError):
        return ErrorCategory.REFUSED, "connection refused"
    if isinstance(exc, OSError):
        return ErrorCategory.UNEXPECTED, _sanitize_error(f"{type(exc).__name__}: {exc}")
    return ErrorCategory.UNEXPECTED, _sanitize_error(f"{type(exc).__name__}: {exc}")


async def perform_check(target: TargetConfig, timeout: float | None = None) -> CheckResult:
    """Perform one health probe for ``target`` and never raise.

    Args:
        target: Target configuration.
        timeout: Optional override for the configured connection timeout.
    """
    started = time.monotonic()
    checked_at = time.time()
    effective_timeout = float(
        timeout if timeout is not None else (target.timeout if target.timeout is not None else DEFAULT_TIMEOUT)
    )
    http_status: int | None = None
    address = ""
    try:
        if target.health_protocol == "tcp":
            address = await _check_tcp(target, effective_timeout)
        else:
            http_status, address = await _check_http(target, effective_timeout)
        latency = (time.monotonic() - started) * 1000.0
        return CheckResult(
            target=target.name,
            ok=True,
            latency_ms=round(latency, 2),
            checked_at=checked_at,
            http_status=http_status,
            resolved_address=address,
        )
    except _CheckFailure as failure:
        latency = (time.monotonic() - started) * 1000.0
        return CheckResult.failure(
            target.name,
            round(latency, 2),
            checked_at,
            failure.kind,
            failure.message,
            http_status=failure.http_status,
            resolved_address=failure.address,
        )
    except Exception as exc:  # pragma: no cover - defensive isolation
        latency = (time.monotonic() - started) * 1000.0
        kind, message = _classify_connection_error(exc)
        return CheckResult.failure(target.name, round(latency, 2), checked_at, kind, message)


class _CheckFailure(Exception):
    def __init__(
        self,
        kind: ErrorCategory,
        message: str,
        *,
        http_status: int | None = None,
        address: str = "",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = _sanitize_error(message)
        self.http_status = http_status
        self.address = address


async def _check_tcp(target: TargetConfig, timeout: float) -> str:
    try:
        _, writer, address = await _open_connection(target.host, target.port, timeout)
    except Exception as exc:
        kind, message = _classify_connection_error(exc)
        raise _CheckFailure(kind, message) from exc
    await _close_writer(writer)
    return address


def _parse_status_line(line: bytes) -> int:
    parts = line.split(b" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise _CheckFailure(ErrorCategory.PROTOCOL, "malformed HTTP status line")
    return int(parts[1])


async def _read_headers(reader: asyncio.StreamReader, timeout: float) -> bytes:
    try:
        data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    except asyncio.LimitOverrunError as exc:
        raise _CheckFailure(ErrorCategory.PROTOCOL, "HTTP headers exceed size limit") from exc
    except asyncio.IncompleteReadError as exc:
        raise _CheckFailure(ErrorCategory.PROTOCOL, "HTTP response ended before headers completed") from exc
    except TimeoutError as exc:
        raise _CheckFailure(ErrorCategory.TIMEOUT, "timed out reading HTTP headers") from exc
    if len(data) > MAX_HTTP_HEADERS_BYTES:
        raise _CheckFailure(ErrorCategory.PROTOCOL, "HTTP headers exceed size limit")
    return data


async def _read_bounded_body(
    reader: asyncio.StreamReader, headers: bytes, timeout: float
) -> bytes:
    """Read at most MAX_RESPONSE_BYTES of the response body (without chunk decoding)."""
    header_text = headers.decode("latin-1", errors="replace")
    content_length = None
    for line in header_text.split("\r\n"):
        if line.lower().startswith("content-length:"):
            try:
                content_length = max(0, min(int(line.split(":", 1)[1].strip()), MAX_RESPONSE_BYTES))
            except ValueError:
                content_length = None
            break
    if content_length is not None:
        try:
            return await asyncio.wait_for(reader.readexactly(content_length), timeout=timeout)
        except (TimeoutError, asyncio.IncompleteReadError):
            return b""
    # For chunked or unknown-length bodies, read whatever arrives up to the cap.
    chunks: list[bytes] = []
    total = 0
    while total < MAX_RESPONSE_BYTES:
        try:
            chunk = await asyncio.wait_for(reader.read(8192), timeout=min(timeout, 1.0))
        except TimeoutError:
            break
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


async def _check_http(target: TargetConfig, timeout: float) -> tuple[int, str]:
    tls = target.protocol == "https"
    try:
        reader, writer, address = await _open_connection(
            target.host, target.port, timeout, tls=tls, tls_verify=target.tls_verify
        )
    except Exception as exc:
        kind, message = _classify_connection_error(exc)
        raise _CheckFailure(kind, message) from exc
    try:
        request = (
            f"GET {target.path} HTTP/1.1\r\n"
            f"Host: {_host_header(target.host, target.port)}\r\n"
            "User-Agent: PortListener/2.0\r\n"
            "Accept: */*\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii")
        writer.write(request)
        try:
            await asyncio.wait_for(writer.drain(), timeout=timeout)
        except TimeoutError as exc:
            raise _CheckFailure(
                ErrorCategory.TIMEOUT, "timed out sending HTTP request", address=address
            ) from exc
        except OSError as exc:
            raise _CheckFailure(
                ErrorCategory.UNEXPECTED, f"HTTP write failed: {exc}", address=address
            ) from exc

        headers = await _read_headers(reader, timeout)
        status_line = headers.split(b"\r\n", 1)[0]
        status = _parse_status_line(status_line)
        if status not in target.expected_status:
            raise _CheckFailure(
                ErrorCategory.HTTP_STATUS,
                f"unexpected HTTP status {status} (expected {list(target.expected_status)}) from {address}",
                http_status=status,
                address=address,
            )
        if target.response_contains is not None:
            body = await _read_bounded_body(reader, headers, timeout)
            needle = target.response_contains.encode("utf-8")
            if needle not in body and needle not in headers:
                raise _CheckFailure(
                    ErrorCategory.HTTP_BODY,
                    f"HTTP response did not contain expected text (status {status})",
                    http_status=status,
                    address=address,
                )
        return status, address
    finally:
        await _close_writer(writer)
