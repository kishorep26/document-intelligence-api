from __future__ import annotations

import pytest

from docai.webhooks.signing import sign, verify
from docai.webhooks.urls import UnsafeWebhookURL, check_resolved, check_url_syntax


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


async def test_resolution_guard_blocks_loopback_names() -> None:
    with pytest.raises(UnsafeWebhookURL):
        await check_resolved("https://localhost/hook", allow_private=False)
    await check_resolved("https://localhost/hook", allow_private=True)
