"""Webhook URL safety (SSRF guard).

Two layers:
1. ``check_url_syntax`` at submission time rejects non-http(s) URLs, plain http in
   production, and literal non-public IPs / internal host names.
2. ``resolve_public`` at delivery time resolves the host *once*, rejects the URL if any
   address is non-public, and returns the address the caller must connect to. Delivery then
   connects to that IP (with Host header and TLS SNI set to the original host name), so a DNS
   answer that changes between check and connect (DNS rebinding) cannot redirect the request.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit, urlunsplit

import anyio

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# NAT64 prefixes translate to IPv4 (e.g. 64:ff9b::7f00:1 -> 127.0.0.1); Python 3.12.0
# reports the well-known prefix as global, so check the embedded address explicitly.
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


class UnsafeWebhookURL(ValueError):
    pass


def is_public(addr: IPAddress) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return is_public(addr.ipv4_mapped)
        if any(addr in net for net in _NAT64):
            return is_public(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        if addr.sixtofour is not None:
            return is_public(addr.sixtofour)
    return bool(addr.is_global) and not addr.is_multicast


def _split(url: str) -> tuple[SplitResult, int | None]:
    """urlsplit + port parsing; malformed URLs (bad port, unclosed IPv6 bracket) raise
    UnsafeWebhookURL instead of a bare ValueError."""
    try:
        parsed = urlsplit(url)
        return parsed, parsed.port
    except ValueError as exc:
        raise UnsafeWebhookURL(f"invalid webhook_url: {exc}") from exc


def check_url_syntax(url: str, allow_private: bool) -> None:
    parsed, _port = _split(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise UnsafeWebhookURL("webhook_url must be an absolute http(s) URL")
    if parsed.username or parsed.password:
        raise UnsafeWebhookURL("webhook_url must not contain credentials")
    if allow_private:
        return
    if parsed.scheme == "http":
        raise UnsafeWebhookURL("webhook_url must use https")
    host = parsed.hostname
    if host == "localhost" or host.endswith((".localhost", ".internal", ".local")):
        raise UnsafeWebhookURL("webhook_url host is not publicly routable")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        return  # a host name; resolved and checked again at delivery time
    if not is_public(literal):
        raise UnsafeWebhookURL("webhook_url host is not publicly routable")


@dataclass(frozen=True)
class PinnedTarget:
    """Where to connect (``connect_url``) and what to present (``host_header``/``sni``)."""

    connect_url: str
    host_header: str
    sni_hostname: str | None
    address: str


async def resolve_public(url: str, allow_private: bool) -> PinnedTarget:
    parts, explicit_port = _split(url)
    host = parts.hostname or ""
    port = explicit_port or (443 if parts.scheme == "https" else 80)
    try:
        literal: IPAddress | None = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        addresses: list[IPAddress] = [literal]
    else:
        try:
            infos = await anyio.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            raise UnsafeWebhookURL(f"cannot resolve {host}: {exc}") from exc
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    if not addresses:
        raise UnsafeWebhookURL(f"{host} has no addresses")
    if not allow_private:
        bad = [a for a in addresses if not is_public(a)]
        if bad:
            raise UnsafeWebhookURL(f"{host} resolves to non-public address {bad[0]}")
    addr = addresses[0]
    ip_host = f"[{addr}]" if addr.version == 6 else str(addr)
    netloc = f"{ip_host}:{explicit_port}" if explicit_port else ip_host
    host_header = parts.netloc.rsplit("@", 1)[-1]
    sni = host if parts.scheme == "https" and literal is None else None
    connect_url = urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))
    return PinnedTarget(connect_url, host_header, sni, str(addr))
