from __future__ import annotations

from docai.core.config import Settings
from docai.llm.base import LLMProvider


def build_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "anthropic":
        from docai.llm.anthropic_provider import AnthropicProvider

        return AnthropicProvider(
            model=settings.anthropic_model,
            effort=settings.anthropic_effort,
            max_tokens=settings.anthropic_max_tokens,
            server_fallbacks=settings.anthropic_server_fallbacks,
            timeout_s=settings.anthropic_timeout_s,
        )
    from docai.llm.fake import FakeProvider

    return FakeProvider()
