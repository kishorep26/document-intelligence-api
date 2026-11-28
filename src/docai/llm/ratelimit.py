"""Parse provider rate-limit headers into a wait time.

Groq (OpenAI-compatible) sends ``retry-after`` (seconds) on a 429 plus
``x-ratelimit-reset-requests`` / ``x-ratelimit-reset-tokens`` as durations such as
``"2m59.56s"`` or ``"7.66s"``. Anthropic sends ``retry-after`` (seconds) and
``anthropic-ratelimit-*-reset`` timestamps; ``retry-after`` is enough there.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

DEFAULT_WAIT_S = 10.0
MAX_WAIT_S = 3600.0
_UNIT_S = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration(value: str | None) -> float | None:
    """'2m59.56s' -> 179.56, '7.66s' -> 7.66, '120ms' -> 0.12, '3' -> 3.0; None if unparsable."""
    if not value:
        return None
    text = value.strip().lower()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    parts = _PART.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        return None
    return sum(float(n) * _UNIT_S[u] for n, u in parts)


def retry_after_seconds(headers: Mapping[str, str], *, exhausted_hint: bool = False) -> float:
    """Best wait time from a 429 response.

    ``retry-after`` wins when present. Otherwise use the reset time of the limit that ran
    out: tokens-per-minute normally, requests (per day on Groq) only when remaining requests
    are 0 (``x-ratelimit-reset-requests`` counts down to the *daily* reset, which would be a
    needlessly long wait for a per-minute token limit).
    """
    lowered = {k.lower(): v for k, v in headers.items()}
    explicit = parse_duration(lowered.get("retry-after"))
    if explicit is not None:
        return min(max(explicit, 0.5), MAX_WAIT_S)
    waits = []
    tokens = parse_duration(lowered.get("x-ratelimit-reset-tokens"))
    if tokens is not None:
        waits.append(tokens)
    if lowered.get("x-ratelimit-remaining-requests") == "0" or exhausted_hint:
        requests = parse_duration(lowered.get("x-ratelimit-reset-requests"))
        if requests is not None:
            waits.append(requests)
    wait = max(waits) if waits else DEFAULT_WAIT_S
    return min(max(wait, 0.5), MAX_WAIT_S)
