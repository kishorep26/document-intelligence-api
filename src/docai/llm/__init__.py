from __future__ import annotations

from docai.core.config import Settings
from docai.llm.base import LLMProvider


def build_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "anthropic":
        from docai.llm.anthropic_provider import AnthropicProvider

        return AnthropicProvider(
            model=settings.anthropic_model,
            classify_effort=settings.anthropic_classify_effort,
            extract_effort=settings.anthropic_extract_effort,
            server_fallbacks=settings.anthropic_server_fallbacks,
            timeout_s=settings.anthropic_timeout_s,
        )
    from docai.llm.fake import FakeProvider

    return FakeProvider()
