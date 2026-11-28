from __future__ import annotations

import ipaddress
import socket
from typing import Any

import pytest

from docai.webhooks import urls
from docai.webhooks.signing import sign, verify
from docai.webhooks.urls import UnsafeWebhookURL, check_url_syntax, is_public, resolve_public


def test_sign_and_verify() -> None:
    header = sign("whsec_x", b'{"a":1}', timestamp=1_700_000_000)
    assert header.startswith("t=1700000000,v1=")
    assert verify("whsec_x", b'{"a":1}', header, now=1_700_000_010)


def test_verify_rejects_tampering_wrong_secret_and_replay() -> None:
    header = sign("whsec_x", b"body", timestamp=1_700_000_000)
    assert not verify("whsec_x", b"body2", header, now=1_700_000_000)
    assert not verify("whsec_y", b"body", header, now=1_700_000_000)
    assert not verify("whsec_x", b"body", header, now=1_700_000_000 + 3600)
    assert not verify("whsec_x", b"body", "garbage", now=1_700_000_000)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/hook",
        "http://example.com/hook",
        "https://localhost/hook",
        "https://127.0.0.1/hook",
        "https://10.0.0.5/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/hook",
        "not a url",
    ],
)
def test_unsafe_urls_rejected(url: str) -> None:
    with pytest.raises(UnsafeWebhookURL):
        check_url_syntax(url, allow_private=False)


def test_safe_and_dev_urls() -> None:
    check_url_syntax("https://hooks.example.com/docai", allow_private=False)
    check_url_syntax("http://localhost:9000/hook", allow_private=True)


def _fake_dns(monkeypatch: pytest.MonkeyPatch, answers: dict[str, list[str]]) -> None:
    async def getaddrinfo(host: str, port: Any, **kw: Any) -> list[Any]:
        return [
            (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
            for a in answers[host]
        ]

    monkeypatch.setattr(urls.anyio, "getaddrinfo", getaddrinfo)


async def test_resolution_rejects_any_private_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_dns(monkeypatch, {"rebind.example": ["93.184.216.34", "127.0.0.1"]})
    with pytest.raises(UnsafeWebhookURL):
        await resolve_public("https://rebind.example/hook", allow_private=False)


async def test_resolution_pins_the_checked_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Delivery connects to the IP that was checked; Host and SNI keep the real name."""
    _fake_dns(monkeypatch, {"hooks.example.com": ["93.184.216.34"]})
    t = await resolve_public("https://hooks.example.com:8443/a?b=1", allow_private=False)
    assert t.connect_url == "https://93.184.216.34:8443/a?b=1"
    assert t.host_header == "hooks.example.com:8443"
    assert t.sni_hostname == "hooks.example.com"
    v6 = await resolve_public("http://[2606:4700::1111]/x", allow_private=False)
    assert v6.connect_url == "http://[2606:4700::1111]/x" and v6.sni_hostname is None


@pytest.mark.parametrize(
    "addr",
    ["64:ff9b::7f00:1", "64:ff9b::a00:1", "::ffff:127.0.0.1", "2002:7f00:1::", "ff02::1", "::1"],
)
def test_tunnelled_and_special_ipv6_are_not_public(addr: str) -> None:
    assert not is_public(ipaddress.ip_address(addr))


def test_public_addresses() -> None:
    assert is_public(ipaddress.ip_address("93.184.216.34"))
    assert is_public(ipaddress.ip_address("64:ff9b::5db8:d822"))  # NAT64 of a public IPv4


def test_non_ascii_signature_is_rejected_not_raised() -> None:
    header = "t=1700000000,v1=\u00e9\u00e9"
    assert not verify("whsec_x", b"body", header, now=1_700_000_000)


def test_backoff_grows_to_hours_with_jitter() -> None:
    import itertools
    import random

    from docai.webhooks.delivery import backoff

    rng = random.Random(1)
    delays = [backoff(n, rng).total_seconds() for n in range(1, 13)]
    assert 24 <= delays[0] <= 36
    assert all(b > a for a, b in itertools.pairwise(delays[:6]))
    assert 4.8 * 3600 <= delays[-1] <= 7.2 * 3600
    assert sum(delays) > 12 * 3600  # retries span most of a day


@pytest.mark.parametrize(
    "url", ["https://example.com:99999/x", "https://example.com:abc/x", "https://[::1/x"]
)
async def test_malformed_ports_and_brackets_are_unsafe_not_crashes(url: str) -> None:
    with pytest.raises(UnsafeWebhookURL):
        check_url_syntax(url, allow_private=False)
    with pytest.raises(UnsafeWebhookURL):
        await resolve_public(url, allow_private=True)
