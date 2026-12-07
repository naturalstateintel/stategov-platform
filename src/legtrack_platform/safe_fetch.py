"""Guarded HTTPS fetch for addresses a user pastes in (SSRF guard).

Used by the calendar import: a reader pastes their Outlook or Google calendar's
private ICS address and the server fetches it. Anything a user can point the
server at must not reach our own network, so every fetch here:

- accepts https only (the caller rewrites webcal first), on port 443, with no
  user:password part;
- resolves the host and refuses the request if ANY resolved address is not a
  public unicast address (private, loopback, link-local, multicast, reserved,
  unspecified, CGNAT 100.64.0.0/10, and the IPv4-mapped, 6to4, NAT64 and
  Teredo forms that smuggle one of those inside an IPv6 address);
- connects to the address it vetted, not to whatever a second DNS lookup
  returns (no DNS rebinding), while TLS still verifies the certificate against
  the hostname and sends it as SNI and Host;
- follows at most 3 redirects, re-checking every hop the same way;
- stops after 10 seconds in total and after 2 MB of body.

The URL itself is a secret capability (anyone holding it can read the
calendar), so nothing in this module logs it or puts it in an exception
message. Failures carry only a short code.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlsplit

import httpcore

MAX_BYTES = 2 * 1024 * 1024
TOTAL_TIMEOUT_S = 10.0
MAX_REDIRECTS = 3
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_USER_AGENT = "StateGov-Calendar/1.0"

# Failure codes, also the API's 422 detail codes.
NOT_HTTPS = "not_https"
BLOCKED_ADDRESS = "blocked_address"
UNREACHABLE = "unreachable"
TOO_LARGE = "too_large"

# httpcore's exceptions share no common base class.
_HTTPCORE_ERRORS = (
    httpcore.NetworkError,
    httpcore.ProtocolError,
    httpcore.TimeoutException,
    httpcore.ConnectionNotAvailable,
    httpcore.ProxyError,
    httpcore.UnsupportedProtocol,
)

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


class FetchError(Exception):
    """A guarded fetch failed. `code` is safe to show; the URL is never kept."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def is_public_address(raw: str) -> bool:
    """True only for a globally routable unicast address."""
    try:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return is_public_address(str(addr.ipv4_mapped))
        if addr.sixtofour is not None:
            return is_public_address(str(addr.sixtofour))
        if addr.teredo is not None:
            return False
        if addr in _NAT64:
            return is_public_address(str(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)))
        if addr in _NAT64_LOCAL or addr.is_site_local:
            return False
    else:
        if addr in _CGNAT:
            return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    return addr.is_global


@dataclass(frozen=True)
class Target:
    """A vetted request target: the URL, its hostname, and the pinned address."""

    url: str
    host: str
    ip: str


def check_url(url: str) -> tuple[str, str]:
    """(normalised url, hostname) for an acceptable https URL, else FetchError."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise FetchError(NOT_HTTPS) from exc
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise FetchError(NOT_HTTPS)
    if parts.username is not None or parts.password is not None:
        raise FetchError(NOT_HTTPS)
    if port not in (None, 443):
        raise FetchError(BLOCKED_ADDRESS)
    host = parts.hostname.rstrip(".").lower()
    if not host:
        raise FetchError(NOT_HTTPS)
    return url, host


Resolver = Callable[[str], Awaitable[list[str]]]


async def system_resolver(host: str) -> list[str]:
    """Every address the system resolver returns for host, port 443."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    out: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = str(sockaddr[0])
        if ip not in out:
            out.append(ip)
    return out


async def vet(url: str, resolver: Resolver) -> Target:
    """Check the URL and its every resolved address; pin one public address."""
    url, host = check_url(url)
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        ips = [str(literal)]
    else:
        try:
            ips = await resolver(host)
        except (OSError, UnicodeError) as exc:
            raise FetchError(UNREACHABLE) from exc
    if not ips:
        raise FetchError(UNREACHABLE)
    if not all(is_public_address(ip) for ip in ips):
        raise FetchError(BLOCKED_ADDRESS)
    # Prefer IPv4: not every host we deploy to has IPv6 egress.
    v4 = [ip for ip in ips if ":" not in ip]
    return Target(url=url, host=host, ip=(v4 or ips)[0])


class Response(Protocol):
    status: int
    headers: list[tuple[bytes, bytes]]

    def aiter_bytes(self) -> AsyncIterator[bytes]: ...


Opener = Callable[[Target, list[tuple[bytes, bytes]]], AbstractAsyncContextManager[Response]]


class PinnedBackend(httpcore.AsyncNetworkBackend):
    """Opens every TCP connection to one vetted address.

    httpcore still runs TLS with the URL's hostname as server_hostname, so the
    certificate is checked against the name the user gave and SNI is sent; only
    the address the socket goes to is fixed.
    """

    def __init__(self, ip: str, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._ip = ip
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._inner.connect_tcp(
            self._ip, port, timeout=timeout, local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(self, *args, **kwargs):  # pragma: no cover
        raise httpcore.ConnectError("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


@dataclass
class _HttpcoreResponse:
    status: int
    headers: list[tuple[bytes, bytes]]
    _raw: httpcore.Response

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        async for chunk in self._raw.aiter_stream():
            yield chunk


@asynccontextmanager
async def pinned_opener(
    target: Target, headers: list[tuple[bytes, bytes]]
) -> AsyncIterator[Response]:
    """GET target.url over a connection pinned to target.ip."""
    pool = httpcore.AsyncConnectionPool(
        ssl_context=ssl.create_default_context(),
        network_backend=PinnedBackend(target.ip),
        max_connections=1,
        retries=0,
    )
    try:
        async with pool.stream("GET", target.url, headers=headers) as raw:
            yield _HttpcoreResponse(status=raw.status, headers=list(raw.headers), _raw=raw)
    finally:
        await pool.aclose()


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> str | None:
    for k, v in headers:
        if k.lower() == name:
            return v.decode("latin-1").strip()
    return None


async def _read_capped(resp: Response, max_bytes: int) -> bytes:
    length = _header(resp.headers, b"content-length")
    if length and length.isdigit() and int(length) > max_bytes:
        raise FetchError(TOO_LARGE)
    encoding = (_header(resp.headers, b"content-encoding") or "identity").lower()
    if encoding in ("gzip", "x-gzip"):
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        inflater = zlib.decompressobj()
    elif encoding == "identity":
        inflater = None
    else:
        raise FetchError(UNREACHABLE)
    out = bytearray()
    raw_total = 0
    async for chunk in resp.aiter_bytes():
        raw_total += len(chunk)
        if raw_total > max_bytes:
            raise FetchError(TOO_LARGE)
        if inflater is not None:
            # Bounded inflate so a small compressed bomb cannot grow past the cap.
            chunk = inflater.decompress(chunk, max_bytes + 1 - len(out))
            if inflater.unconsumed_tail:
                raise FetchError(TOO_LARGE)
        out.extend(chunk)
        if len(out) > max_bytes:
            raise FetchError(TOO_LARGE)
    if inflater is not None:
        out.extend(inflater.flush())
        if len(out) > max_bytes:
            raise FetchError(TOO_LARGE)
    return bytes(out)


async def _fetch(
    url: str, resolver: Resolver, opener: Opener, max_bytes: int, max_redirects: int
) -> bytes:
    for _hop in range(max_redirects + 1):
        target = await vet(url, resolver)
        headers = [
            (b"Host", target.host.encode("idna")),
            (b"User-Agent", _USER_AGENT.encode()),
            (b"Accept", b"text/calendar, */*;q=0.5"),
            (b"Accept-Encoding", b"gzip, identity"),
        ]
        try:
            async with opener(target, headers) as resp:
                if resp.status in _REDIRECT_STATUSES:
                    location = _header(resp.headers, b"location")
                    if not location:
                        raise FetchError(UNREACHABLE)
                    url = urljoin(target.url, location)
                    continue
                if resp.status != 200:
                    raise FetchError(UNREACHABLE)
                return await _read_capped(resp, max_bytes)
        except FetchError:
            raise
        except (*_HTTPCORE_ERRORS, OSError, ssl.SSLError, UnicodeError, ValueError) as exc:
            # Deliberately no message: httpcore errors can name the host or path.
            raise FetchError(UNREACHABLE) from exc
    raise FetchError(UNREACHABLE)


async def fetch(
    url: str,
    *,
    resolver: Resolver | None = None,
    opener: Opener | None = None,
    max_bytes: int = MAX_BYTES,
    timeout: float = TOTAL_TIMEOUT_S,
    max_redirects: int = MAX_REDIRECTS,
) -> bytes:
    """The body at url, fetched under every guard above, or FetchError(code)."""
    try:
        async with asyncio.timeout(timeout):
            return await _fetch(
                url, resolver or system_resolver, opener or pinned_opener, max_bytes, max_redirects
            )
    except TimeoutError as exc:
        raise FetchError(UNREACHABLE) from exc
