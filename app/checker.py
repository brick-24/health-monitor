"""URL SSRF validation and asynchronous HTTP target pinging."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import ipaddress
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx

_BLOCKED_HOSTNAMES = {"localhost", "metadata.google.internal"}
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5
_MAX_BODY_BYTES = 4096


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_disallowed_ip(ip.ipv4_mapped)
    return False


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = host.split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def validate_target_url(url: str, allow_private: bool = False) -> str:
    """Validate an HTTP(S) target URL and block SSRF to private/internal addresses."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("URL must not be empty")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError("URL scheme must be http or https")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("URL must include a hostname")

    # Accessing parsed.port validates port range (1..65535) and raises ValueError if invalid.
    port = parsed.port

    if allow_private:
        return cleaned

    normalized_host = hostname.lower().rstrip(".")
    if (
        normalized_host in _BLOCKED_HOSTNAMES
        or normalized_host.endswith(".localhost")
        or normalized_host.endswith(".metadata.google.internal")
    ):
        raise ValueError(f"Blocked internal hostname: {hostname}")

    ip_literal = _parse_ip(normalized_host)
    if ip_literal is not None:
        if _is_disallowed_ip(ip_literal):
            raise ValueError(f"Blocked private or reserved IP address: {ip_literal}")
        return cleaned

    resolved_port = port or (443 if scheme == "https" else 80)
    try:
        addr_infos = socket.getaddrinfo(
            normalized_host, resolved_port, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        raise ValueError(f"Could not resolve hostname '{hostname}': {exc}") from exc

    if not addr_infos:
        raise ValueError(f"No DNS records found for hostname '{hostname}'")

    for _family, _socktype, _proto, _canonname, sockaddr in addr_infos:
        ip_str = sockaddr[0]
        resolved_ip = _parse_ip(ip_str)
        if resolved_ip is None or _is_disallowed_ip(resolved_ip):
            raise ValueError(
                f"Hostname '{hostname}' resolves to disallowed IP address: {ip_str}"
            )

    return cleaned


def _format_error(exc: Exception) -> str:
    message = str(exc).strip()
    if not message:
        message = type(exc).__name__
    else:
        message = f"{type(exc).__name__}: {message}" if isinstance(exc, httpx.HTTPError) else message
    return message[:500]


async def ping_target(
    client: httpx.AsyncClient,
    url: str,
    method: str = "GET",
    timeout_seconds: int = 10,
    expected_status: int = 200,
    allow_private: bool = False,
) -> dict:
    """Ping a target URL safely with SSRF checks on initial and redirected hops."""
    start = time.perf_counter()
    current_url = url
    current_method = method.upper()

    try:
        for redirect_count in range(_MAX_REDIRECTS + 1):
            await asyncio.to_thread(validate_target_url, current_url, allow_private)

            async with client.stream(
                current_method,
                current_url,
                timeout=timeout_seconds,
                follow_redirects=False,
            ) as response:
                location = response.headers.get("location")
                if response.status_code in _REDIRECT_CODES and location:
                    if redirect_count >= _MAX_REDIRECTS:
                        raise ValueError(f"Too many redirects (>{_MAX_REDIRECTS})")
                    current_url = urljoin(current_url, location)
                    if response.status_code == 303 and current_method not in {"GET", "HEAD"}:
                        current_method = "GET"
                    continue

                bytes_read = 0
                async for chunk in response.aiter_bytes():
                    bytes_read += len(chunk)
                    if bytes_read >= _MAX_BODY_BYTES:
                        break

                elapsed = time.perf_counter() - start
                latency_ms = max(1, int(round(elapsed * 1000)))
                is_up = response.status_code == expected_status
                error = (
                    None
                    if is_up
                    else f"Unexpected status {response.status_code} (expected {expected_status})"
                )
                return {
                    "is_up": is_up,
                    "status_code": response.status_code,
                    "latency_ms": latency_ms,
                    "error": error,
                    "checked_at": datetime.now(timezone.utc),
                }
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        elapsed = time.perf_counter() - start
        latency_ms = max(1, int(round(elapsed * 1000)))
        return {
            "is_up": False,
            "status_code": None,
            "latency_ms": latency_ms,
            "error": _format_error(exc),
            "checked_at": datetime.now(timezone.utc),
        }

    elapsed = time.perf_counter() - start
    latency_ms = max(1, int(round(elapsed * 1000)))
    return {
        "is_up": False,
        "status_code": None,
        "latency_ms": latency_ms,
        "error": f"Too many redirects (>{_MAX_REDIRECTS})",
        "checked_at": datetime.now(timezone.utc),
    }
