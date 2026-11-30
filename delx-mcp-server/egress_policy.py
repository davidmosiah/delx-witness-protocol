"""Central outbound egress policy with SSRF, DNS-rebinding, and redirect protection."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpcore
import httpx
from httpcore._backends.auto import AutoBackend

from config import settings

_IPV4_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_IPV4_LINK_LOCAL = ipaddress.ip_network("169.254.0.0/16")
_IPV4_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")
_IPV4_BENCHMARK = ipaddress.ip_network("198.18.0.0/15")
_IPV4_TEST_NETS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
)
_IPV6_ULA = ipaddress.ip_network("fc00::/7")
_IPV6_LINK_LOCAL = ipaddress.ip_network("fe80::/10")
_IPV6_SITE_LOCAL = ipaddress.ip_network("fec0::/10")
_IPV6_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_IPV6_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.goog",
        "metadata.google.internal",
        "instance-data",
    }
)
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
    ".home.arpa",
    ".intranet",
    ".corp",
    ".lan",
    ".arpa",
)
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_DNS_RESOLVE_TIMEOUT_SECONDS = 3.0
_MAX_TIMEOUT_SECONDS = 10.0

ResolverFn = Callable[[str, int], Awaitable[list[tuple[Any, ...]]]]


class EgressPolicyError(ValueError):
    """Raised when an outbound target violates egress security policy."""


@dataclass(frozen=True)
class EgressDecision:
    normalized_url: str
    host: str
    port: int
    feature: str
    addresses: tuple[str, ...] = ()


def is_public_ip(raw_or_addr: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True iff the address is strictly globally routable and non-private."""
    if isinstance(raw_or_addr, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        addr: ipaddress.IPv4Address | ipaddress.IPv6Address = raw_or_addr
    else:
        raw = str(raw_or_addr or "").strip().split("%", 1)[0]
        if not raw:
            return False
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            return False

    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return is_public_ip(addr.ipv4_mapped)
        if addr.sixtofour is not None and not is_public_ip(addr.sixtofour):
            return False
        if addr.teredo is not None:
            server_ip, client_ip = addr.teredo
            if not is_public_ip(server_ip) or not is_public_ip(client_ip):
                return False
        if addr in _IPV6_NAT64_WELL_KNOWN or addr in _IPV6_NAT64_LOCAL:
            return False
        if addr in _IPV6_ULA or addr in _IPV6_LINK_LOCAL or addr in _IPV6_SITE_LOCAL or addr.is_site_local:
            return False
    else:
        if addr in _IPV4_CGNAT or addr in _IPV4_LINK_LOCAL or addr in _IPV4_THIS_NETWORK or addr in _IPV4_BENCHMARK:
            return False
        if any(addr in net for net in _IPV4_TEST_NETS):
            return False

    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _is_obfuscated_ipv4(host: str) -> bool:
    """Detect non-canonical IPv4 literals accepted by inet_aton (octal, hex, short, integer)."""
    try:
        socket.inet_aton(host)
    except OSError:
        return False
    return True


async def _default_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
    loop = asyncio.get_running_loop()
    return await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
        timeout=_DNS_RESOLVE_TIMEOUT_SECONDS,
    )


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connect TCP exclusively to the vetted IP address, preventing DNS rebinding."""

    def __init__(
        self,
        pinned: dict[tuple[str, int], str],
        backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._pinned = {
            (host.lower().rstrip("."), int(port)): str(address).strip()
            for (host, port), address in pinned.items()
        }
        self._backend = backend or AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        key = (str(host or "").lower().rstrip("."), int(port))
        address = self._pinned.get(key)
        if not address:
            raise httpcore.ConnectError("unvalidated egress host")
        if not is_public_ip(address):
            raise httpcore.ConnectError("non-public pinned egress address")
        return await self._backend.connect_tcp(
            address,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are forbidden for outbound egress")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX async transport backed by a single-shot pinned connection pool."""

    def __init__(
        self,
        pinned: dict[tuple[str, int], str],
        *,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=1,
            max_keepalive_connections=0,
            keepalive_expiry=0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=_PinnedNetworkBackend(pinned, backend=network_backend),
        )


def _clamp_timeout(timeout: httpx.Timeout | float) -> httpx.Timeout:
    if isinstance(timeout, httpx.Timeout):
        return httpx.Timeout(
            timeout=min(float(timeout.read or _MAX_TIMEOUT_SECONDS), _MAX_TIMEOUT_SECONDS),
            connect=min(float(timeout.connect or 3.0), 5.0),
            read=min(float(timeout.read or 5.0), _MAX_TIMEOUT_SECONDS),
            write=min(float(timeout.write or 5.0), _MAX_TIMEOUT_SECONDS),
            pool=min(float(timeout.pool or 5.0), _MAX_TIMEOUT_SECONDS),
        )
    bounded = max(0.5, min(float(timeout), _MAX_TIMEOUT_SECONDS))
    return httpx.Timeout(bounded, connect=min(3.0, bounded))


class EgressPolicy:
    """Central outbound URL validation, DNS resolution, and pinned delivery policy."""

    def __init__(
        self,
        *,
        allow_http: bool = False,
        allowed_hosts: set[str] | None = None,
        allowed_ports: set[int] | None = None,
        max_url_length: int = 2048,
    ) -> None:
        self.allow_http = bool(allow_http)
        self.allowed_hosts = {h.strip().lower().rstrip(".") for h in (allowed_hosts or set()) if h.strip()}
        if allowed_ports is not None:
            self.allowed_ports = {int(p) for p in allowed_ports}
        else:
            self.allowed_ports = {80, 443} if self.allow_http else {443}
        self.max_url_length = max(64, int(max_url_length))

    def validate_url(self, url: str, *, feature: str = "generic") -> EgressDecision:
        raw = str(url or "").strip()
        if not raw:
            raise EgressPolicyError("callback_url is required")
        if len(raw) > self.max_url_length:
            raise EgressPolicyError(f"callback_url exceeds maximum length ({self.max_url_length})")
        if any(ch.isspace() or ord(ch) <= 32 or 127 <= ord(ch) <= 159 for ch in raw):
            raise EgressPolicyError("callback_url contains invalid whitespace or control characters")

        try:
            parsed = urlparse(raw)
        except ValueError as exc:
            raise EgressPolicyError("callback_url is invalid") from exc
        scheme = (parsed.scheme or "").lower()
        if scheme != "https" and not (self.allow_http and scheme == "http"):
            raise EgressPolicyError("callback_url must use https")
        if not parsed.netloc:
            raise EgressPolicyError("callback_url host is required")
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise EgressPolicyError("callback_url must not contain userinfo")

        try:
            explicit_port = parsed.port
        except ValueError as exc:
            raise EgressPolicyError("callback_url port is invalid") from exc

        default_port = 443 if scheme == "https" else 80
        port = explicit_port if explicit_port is not None else default_port
        if port not in self.allowed_ports:
            raise EgressPolicyError(f"callback_url port {port} is not allowed")

        raw_host = (parsed.hostname or "").strip().lower()
        if not raw_host or "%" in raw_host or raw_host.endswith("..") or ".." in raw_host:
            raise EgressPolicyError("callback_url host is invalid")
        host = raw_host[:-1] if raw_host.endswith(".") else raw_host
        if not host:
            raise EgressPolicyError("callback_url host is invalid")

        host = self._validate_host(host)

        if self.allowed_hosts and host not in self.allowed_hosts:
            raise EgressPolicyError("callback_url host is not allowlisted")

        host_netloc = f"[{host}]" if ":" in host else host
        netloc = host_netloc if port == default_port else f"{host_netloc}:{port}"
        normalized = urlunparse((scheme, netloc, parsed.path or "/", "", parsed.query, ""))
        if len(normalized) > self.max_url_length:
            raise EgressPolicyError(f"callback_url exceeds maximum length ({self.max_url_length})")

        return EgressDecision(
            normalized_url=normalized,
            host=host,
            port=port,
            feature=str(feature or "generic"),
        )

    def _validate_host(self, host: str) -> str:
        if "%" in host:
            raise EgressPolicyError("callback_url host must not contain IPv6 zone identifiers")
        if host in _BLOCKED_HOSTNAMES or any(host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES):
            raise EgressPolicyError("callback_url host cannot target local or internal domains")

        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            addr = None

        if addr is not None:
            if not is_public_ip(addr):
                raise EgressPolicyError(
                    "callback_url host cannot be private, loopback, link-local, site-local, multicast, reserved, or unspecified"
                )
            return str(addr)

        if _is_obfuscated_ipv4(host):
            raise EgressPolicyError("callback_url host uses an obfuscated IP literal")

        if "." not in host and host not in self.allowed_hosts:
            raise EgressPolicyError("callback_url host must be a public domain name")
        if len(host) > 253:
            raise EgressPolicyError("callback_url host is too long")
        labels = host.split(".")
        if any(not _HOSTNAME_LABEL_RE.fullmatch(label) for label in labels):
            raise EgressPolicyError("callback_url host contains invalid characters")
        if labels[-1].isdigit():
            raise EgressPolicyError("callback_url host cannot have a numeric top-level label")
        return host

    async def resolve_url(
        self,
        url: str,
        *,
        feature: str = "generic",
        resolver: ResolverFn | None = None,
    ) -> EgressDecision:
        decision = self.validate_url(url, feature=feature)
        resolve_fn = resolver or _default_resolver
        try:
            answers = await resolve_fn(decision.host, decision.port)
        except (OSError, socket.gaierror, asyncio.TimeoutError) as exc:
            raise EgressPolicyError("callback_url hostname failed DNS resolution") from exc

        addresses: list[str] = []
        for answer in answers or []:
            try:
                sockaddr = answer[4]
                raw_ip = str(sockaddr[0]).split("%", 1)[0]
                addr = ipaddress.ip_address(raw_ip)
            except (IndexError, TypeError, ValueError) as exc:
                raise EgressPolicyError("callback_url DNS resolution returned an invalid address") from exc
            if not is_public_ip(addr):
                raise EgressPolicyError("callback_url resolves to a non-public address")
            canonical = str(addr)
            if canonical not in addresses:
                addresses.append(canonical)

        if not addresses:
            raise EgressPolicyError("callback_url hostname did not resolve to a public address")

        addresses.sort(key=lambda ip: 1 if ":" in ip else 0)
        return EgressDecision(
            normalized_url=decision.normalized_url,
            host=decision.host,
            port=decision.port,
            feature=decision.feature,
            addresses=tuple(addresses),
        )

    def _build_pinned_transport(self, decision: EgressDecision) -> httpx.AsyncBaseTransport:
        return _PinnedAsyncHTTPTransport({(decision.host, decision.port): decision.addresses[0]})

    async def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        feature: str = "webhook",
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | float = 5.0,
        max_response_bytes: int = 0,
        resolver: ResolverFn | None = None,
    ) -> int:
        decision = await self.resolve_url(url, feature=feature, resolver=resolver)
        transport = self._build_pinned_transport(decision)
        effective_timeout = _clamp_timeout(timeout)
        async with httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=effective_timeout,
        ) as client:
            async with client.stream(
                "POST",
                decision.normalized_url,
                json=payload,
                headers=headers,
            ) as response:
                if max_response_bytes > 0:
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total >= max_response_bytes:
                            break
                return int(response.status_code)


def webhook_egress_policy() -> EgressPolicy:
    """Build the configured EgressPolicy for webhook registration and delivery."""
    hosts = {
        item.strip().lower().rstrip(".")
        for item in str(getattr(settings, "EGRESS_ALLOWED_HOSTS", "") or "").split(",")
        if item.strip()
    }
    return EgressPolicy(
        allow_http=bool(getattr(settings, "EGRESS_ALLOW_HTTP", False)),
        allowed_hosts=hosts or None,
        max_url_length=500,
    )
