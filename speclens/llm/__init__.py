from __future__ import annotations

from pathlib import Path
from typing import Callable

from ..config import Settings
from .base import Attachment, LLMProvider, LLMResponse, ProviderConfigError, TransientError
from .client import LLM, LLMError, extract_json
from .providers import REGISTRY, make_provider


def build_llm(settings: Settings, on_event: Callable[[str], None] | None = None) -> LLM:
    provider = make_provider(settings.provider, settings.model, settings.api_key, settings.base_url, settings.temperature)
    # GEMINI_FALLBACK_MODEL может содержать цепочку моделей через запятую
    names = [m.strip() for m in (settings.fallback_model or "").split(",") if m.strip()]
    fallbacks = [make_provider(settings.provider, m, settings.api_key, settings.base_url, settings.temperature)
                 for m in dict.fromkeys(names) if m != settings.model]
    return LLM(provider, cache_dir=settings.cache_dir if settings.cache else None,
               min_interval=settings.min_interval, max_retries=settings.max_retries, on_event=on_event,
               fallback=fallbacks)


__all__ = ["LLM", "LLMError", "LLMProvider", "LLMResponse", "Attachment", "ProviderConfigError",
           "TransientError", "REGISTRY", "build_llm", "make_provider", "extract_json", "Path"]
