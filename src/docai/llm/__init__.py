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
    if settings.llm_provider == "openai_compat":
        from docai.llm import pricing
        from docai.llm.openai_compat import OpenAICompatProvider

        if not settings.openai_compat_api_key:
            raise RuntimeError("DOCAI_OPENAI_COMPAT_API_KEY (or GROQ_API_KEY) is not set")
        return OpenAICompatProvider(
            api_key=settings.openai_compat_api_key,
            model=settings.openai_compat_model,
            base_url=settings.openai_compat_base_url,
            max_tokens=settings.openai_compat_max_tokens,
            timeout_s=settings.openai_compat_timeout_s,
            price_in=settings.openai_compat_price_in,
            price_out=settings.openai_compat_price_out,
            unknown_price=pricing.Price.standard(
                settings.unknown_model_price_in, settings.unknown_model_price_out
            ),
        )
    from docai.llm.fake import FakeProvider

    return FakeProvider()
