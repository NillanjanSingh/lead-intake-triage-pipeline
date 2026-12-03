"""SSRF guard for fetching user-influenced URLs (the lead's company website).

The company domain comes from LLM-extracted text, i.e. attacker-controlled.
Without a guard, a lead saying "our site is http://169.254.169.254/" would make
this server fetch cloud metadata or internal services.

Defences:
  * http/https only, no credentials in the URL, ports 80/443 only
  * resolve the hostname ourselves and reject if ANY address is non-public
  * follow redirects manually and re-validate every hop
  * cap the number of redirects, the bytes read and the total time
Known gap: the HTTP client re-resolves the name when it connects, so a DNS
rebinding attack could still race the check (see DECISIONS.md).
"""
import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import httpx

ALLOWED_SCHEMES = {"http", "https"}
ALLOWED_PORTS = {80, 443}
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 3
MAX_BYTES = 256 * 1024
TOTAL_TIMEOUT = 5.0

# Ranges Python's is_global may not flag on its own, listed for clarity.
_EXTRA_BLOCKED = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
        "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/4",
        "::1/128", "fc00::/7", "fe80::/10", "ff00::/8",
        "64:ff9b::/96",  # NAT64 embeds an IPv4 address
        "2002::/16",     # 6to4 embeds an IPv4 address
    )
]


class UnsafeURLError(Exception):
    """The URL (or a redirect target) points somewhere we refuse to fetch."""


class HostNotResolvableError(UnsafeURLError):
    """The hostname has no DNS records (not a security block, just a dead name)."""


@dataclass
class SafeResponse:
    status_code: int
    final_url: str
    body: bytes
    truncated: bool
    note: str | None = None  # set when a later redirect hop failed to connect


Resolver = Callable[[str, int], Awaitable[list[str]]]


def is_blocked_ip(value: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = ipaddress.ip_address(value) if isinstance(value, str) else value
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped  # ::ffff:127.0.0.1 is really 127.0.0.1
    if not ip.is_global or ip.is_multicast:
        return True
    return any(ip in net for net in _EXTRA_BLOCKED if net.version == ip.version)


async def resolve_host(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise HostNotResolvableError(f"DNS resolution failed for {host}: {e}") from e
    return sorted({info[4][0] for info in infos})


async def assert_safe_url(url: str, resolver: Resolver = resolve_host) -> None:
    """Raise UnsafeURLError unless the URL is safe to fetch."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise UnsafeURLError(f"Malformed URL: {e}") from e

    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeURLError(f"Scheme not allowed: {parts.scheme or '(none)'}")
    if parts.username or parts.password:
        raise UnsafeURLError("Credentials in URL are not allowed")
    host = parts.hostname
    if not host:
        raise UnsafeURLError("URL has no host")
    port = port or (443 if parts.scheme.lower() == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise UnsafeURLError(f"Port not allowed: {port}")

    try:
        addresses = [str(ipaddress.ip_address(host))]  # IP literal, no DNS needed
    except ValueError:
        addresses = await resolver(host, port)  # also catches 2130706433 / 0x7f.1 tricks
    if not addresses:
        raise UnsafeURLError(f"No addresses for {host}")
    for addr in addresses:
        # Reject if ANY record is non-public, not just the first.
        if is_blocked_ip(addr):
            raise UnsafeURLError(f"{host} resolves to a blocked address ({addr})")


async def safe_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    resolver: Resolver = resolve_host,
    max_redirects: int = MAX_REDIRECTS,
    max_bytes: int = MAX_BYTES,
    total_timeout: float = TOTAL_TIMEOUT,
) -> SafeResponse:
    """GET a URL, validating the initial URL and every redirect hop.

    The client must be created with follow_redirects=False. Raises
    UnsafeURLError for blocked targets, httpx errors for network failures and
    TimeoutError if total_timeout is exceeded.
    """

    async def _run() -> SafeResponse:
        current = url
        last_redirect: SafeResponse | None = None
        for _ in range(max_redirects + 1):
            await assert_safe_url(current, resolver)
            try:
                stream_cm = client.stream("GET", current)
                resp = await stream_cm.__aenter__()
            except httpx.HTTPError as e:
                if last_redirect is None:
                    raise
                # The site answered (with a redirect) but the target is unreachable:
                # report what we did see instead of pretending it is down.
                last_redirect.note = f"redirect target {current} unreachable: {type(e).__name__}"
                return last_redirect
            try:
                if resp.status_code in REDIRECT_STATUSES and resp.headers.get("location"):
                    last_redirect = SafeResponse(resp.status_code, current, b"", False)
                    current = urljoin(current, resp.headers["location"])
                    continue
                body = bytearray()
                truncated = False
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        del body[max_bytes:]
                        truncated = True
                        break
                return SafeResponse(resp.status_code, current, bytes(body), truncated)
            finally:
                await stream_cm.__aexit__(None, None, None)
        raise UnsafeURLError(f"Too many redirects (more than {max_redirects})")

    async with asyncio.timeout(total_timeout):
        return await _run()
