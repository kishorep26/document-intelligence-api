"""Webhook URL safety checks (SSRF guard)."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

import anyio


class UnsafeWebhookURL(ValueError):
    pass


def check_url_syntax(url: str, allow_private: bool) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise UnsafeWebhookURL("webhook_url must be an absolute http(s) URL")
    if parsed.scheme == "http" and not allow_private:
        raise UnsafeWebhookURL("webhook_url must use https")
    if not allow_private:
        host = parsed.hostname
        if host == "localhost" or host.endswith(".localhost") or host.endswith(".internal"):
            raise UnsafeWebhookURL("webhook_url host is not publicly routable")
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            return  # a hostname; resolved and re-checked at delivery time
        if not literal.is_global:
            raise UnsafeWebhookURL("webhook_url host is not publicly routable")


async def check_resolved(url: str, allow_private: bool) -> None:
    """Resolve the host and refuse private/loopback/link-local targets (DNS rebinding)."""
    if allow_private:
        return
    host = urlparse(url).hostname or ""
    infos = await anyio.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not addr.is_global:
            raise UnsafeWebhookURL(f"{host} resolves to non-public address {addr}")
