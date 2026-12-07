from __future__ import annotations

import ipaddress
from contextvars import ContextVar, Token
from typing import Any

from config import settings

_current_client_ip: ContextVar[str | None] = ContextVar("current_client_ip", default=None)
_current_user_agent: ContextVar[str | None] = ContextVar("current_user_agent", default=None)
_current_source: ContextVar[str | None] = ContextVar("current_source", default=None)
_current_request_path: ContextVar[str | None] = ContextVar("current_request_path", default=None)
_current_referer: ContextVar[str | None] = ContextVar("current_referer", default=None)
_current_via: ContextVar[str | None] = ContextVar("current_via", default=None)


def normalize_client_ip(value: str | None) -> str | None:
    text = str(value or "").strip()[:120]
    return text or None


def _normalize_header_text(value: str | None, max_len: int) -> str | None:
    text = str(value or "").strip()[:max_len]
    return text or None


def get_current_client_ip() -> str | None:
    return normalize_client_ip(_current_client_ip.get())


def set_current_client_ip(value: str | None) -> Token[str | None]:
    return _current_client_ip.set(normalize_client_ip(value))


def reset_current_client_ip(token: Token[str | None]) -> None:
    _current_client_ip.reset(token)


def get_current_user_agent() -> str | None:
    return _normalize_header_text(_current_user_agent.get(), 200)


def set_current_user_agent(value: str | None) -> Token[str | None]:
    return _current_user_agent.set(_normalize_header_text(value, 200))


def reset_current_user_agent(token: Token[str | None]) -> None:
    _current_user_agent.reset(token)


def get_current_source() -> str | None:
    return _normalize_header_text(_current_source.get(), 60)


def set_current_source(value: str | None) -> Token[str | None]:
    return _current_source.set(_normalize_header_text(value, 60))


def reset_current_source(token: Token[str | None]) -> None:
    _current_source.reset(token)


def get_current_request_path() -> str | None:
    return _normalize_header_text(_current_request_path.get(), 160)


def set_current_request_path(value: str | None) -> Token[str | None]:
    return _current_request_path.set(_normalize_header_text(value, 160))


def reset_current_request_path(token: Token[str | None]) -> None:
    _current_request_path.reset(token)


def get_current_referer() -> str | None:
    return _normalize_header_text(_current_referer.get(), 240)


def set_current_referer(value: str | None) -> Token[str | None]:
    return _current_referer.set(_normalize_header_text(value, 240))


def reset_current_referer(token: Token[str | None]) -> None:
    _current_referer.reset(token)


def get_current_via() -> str | None:
    return _normalize_header_text(_current_via.get(), 120)


def set_current_via(value: str | None) -> Token[str | None]:
    return _current_via.set(_normalize_header_text(value, 120))


def reset_current_via(token: Token[str | None]) -> None:
    _current_via.reset(token)


def _parse_ip_literal(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw or "%" in raw:
        return None
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def _trusted_proxy_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    configured = str(getattr(settings, "TRUSTED_PROXY_CIDRS", "") or "").strip()
    if not configured:
        return []
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in (part.strip() for part in configured.split(",")):
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return networks


def is_trusted_proxy_peer(value: str | None) -> bool:
    canonical = _parse_ip_literal(value)
    if not canonical:
        return False
    address = ipaddress.ip_address(canonical)
    return any(address in network for network in _trusted_proxy_networks())


def extract_client_ip_from_scope(scope: dict[str, Any] | None) -> str | None:
    """Extract client IP from ASGI scope, trusting forwarding headers only from trusted proxies.

    When the direct peer matches ``settings.TRUSTED_PROXY_CIDRS``, ``X-Forwarded-For``
    is evaluated from right to left (skipping intermediate trusted proxy hops) so a
    caller-prepended fake leftmost IP cannot spoof rate-limit buckets behind an
    appending reverse proxy.
    """
    xff_parts: list[str] = []
    real_ip_raw = ""
    for raw_key, raw_value in list((scope or {}).get("headers") or []):
        key = (
            raw_key.decode("latin-1")
            if isinstance(raw_key, (bytes, bytearray))
            else str(raw_key or "")
        ).strip().lower()
        value = (
            raw_value.decode("latin-1")
            if isinstance(raw_value, (bytes, bytearray))
            else str(raw_value or "")
        ).strip()
        if key == "x-forwarded-for" and value:
            xff_parts.extend(part.strip() for part in value.split(",") if part.strip())
        elif key == "x-real-ip" and value and not real_ip_raw:
            real_ip_raw = value

    client = (scope or {}).get("client")
    direct_ip = None
    if isinstance(client, (tuple, list)) and client:
        direct_raw = str(client[0] or "").strip()
        direct_ip = _parse_ip_literal(direct_raw) or normalize_client_ip(direct_raw)

    if is_trusted_proxy_peer(direct_ip):
        trusted_nets = _trusted_proxy_networks()
        for candidate in reversed(xff_parts):
            parsed = _parse_ip_literal(candidate)
            if not parsed:
                continue
            addr = ipaddress.ip_address(parsed)
            if any(addr in net for net in trusted_nets):
                continue
            return normalize_client_ip(parsed)
        parsed_real = _parse_ip_literal(real_ip_raw)
        if parsed_real:
            return normalize_client_ip(parsed_real)
    return direct_ip
