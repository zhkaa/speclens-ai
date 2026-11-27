"""Адаптеры провайдеров. Добавить новый = унаследовать LLMProvider и зарегистрировать в REGISTRY."""

from __future__ import annotations

import base64
import re

from .base import Attachment, LLMProvider, LLMResponse, ProviderConfigError, QuotaExhausted, TransientError

RETRY_CODES = {408, 409, 429, 500, 502, 503, 504, 529}


def _retry_after(msg: str) -> float | None:
    m = re.search(r"retry(?:Delay)?['\"]?\s*[:=]?\s*['\"]?(?:in\s+)?(\d+(?:\.\d+)?)\s*s", msg, re.I)
    return float(m.group(1)) if m else None


def _maybe_transient(e: Exception) -> Exception:
    code = getattr(e, "code", None) or getattr(e, "status_code", None) or getattr(e, "status", None)
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = None
    name = type(e).__name__.lower()
    msg = str(e)
    if code == 429 and ("PerDay" in msg or "per day" in msg.lower()):
        return QuotaExhausted(f"Исчерпана суточная квота модели (429 RESOURCE_EXHAUSTED, {msg[msg.find('quotaId'):][:80]})")
    if code in RETRY_CODES or any(k in name for k in ("timeout", "connection", "ratelimit", "overloaded", "unavailable")):
        return TransientError(f"{type(e).__name__}: {e}", _retry_after(str(e)))
    return e


class GeminiProvider(LLMProvider):
    name = "gemini"
    supports_pdf = True

    def __init__(self, model: str, api_key: str | None, temperature: float = 0.0, **_):
        super().__init__(model, temperature)
        if not api_key:
            raise ProviderConfigError("Не задан GEMINI_API_KEY. Получите бесплатный ключ на https://aistudio.google.com/apikey и укажите его в .env")
        try:
            from google import genai
            from google.genai import types
        except ImportError as e:
            raise ProviderConfigError("Не установлен пакет google-genai: pip install google-genai") from e
        self._types = types
        self._client = genai.Client(api_key=api_key)

    def complete(self, system, user, attachments=None, json_mode=True):
        t = self._types
        parts = [t.Part.from_bytes(data=a.data, mime_type=a.mime) for a in (attachments or [])]
        parts.append(t.Part.from_text(text=user))
        cfg = t.GenerateContentConfig(
            system_instruction=system,
            temperature=self.temperature,
            response_mime_type="application/json" if json_mode else "text/plain",
            max_output_tokens=32768,
        )
        try:
            r = self._client.models.generate_content(model=self.model, contents=[t.Content(role="user", parts=parts)], config=cfg)
        except Exception as e:  # noqa: BLE001
            raise _maybe_transient(e) from e
        text = r.text or ""
        if not text:
            raise TransientError("Пустой ответ модели (возможно, сработал фильтр или лимит токенов)")
        u = r.usage_metadata
        return LLMResponse(text, getattr(u, "prompt_token_count", 0) or 0,
                           (getattr(u, "candidates_token_count", 0) or 0) + (getattr(u, "thoughts_token_count", 0) or 0))


class OpenAICompatibleProvider(LLMProvider):
    """OpenAI и все совместимые API: OpenRouter, DeepSeek, Groq, vLLM, Ollama, LM Studio."""

    name = "openai"

    def __init__(self, model: str, api_key: str | None, base_url: str | None = None, temperature: float = 0.0, **_):
        super().__init__(model, temperature)
        try:
            from openai import OpenAI
        except ImportError as e:
            raise ProviderConfigError("Не установлен пакет openai: pip install openai") from e
        if not api_key and not base_url:
            raise ProviderConfigError("Не задан OPENAI_API_KEY (или OPENAI_BASE_URL для совместимого сервера)")
        self._client = OpenAI(api_key=api_key or "not-needed", base_url=base_url)
        self._json_ok = True

    def complete(self, system, user, attachments=None, json_mode=True):
        content: list[dict] | str = user
        if attachments:
            content = [{"type": "image_url", "image_url": {"url": f"data:{a.mime};base64,{base64.b64encode(a.data).decode()}"}}
                       for a in attachments if a.mime.startswith("image/")]
            content.append({"type": "text", "text": user})
        kw = dict(model=self.model, temperature=self.temperature,
                  messages=[{"role": "system", "content": system}, {"role": "user", "content": content}])
        if json_mode and self._json_ok:
            kw["response_format"] = {"type": "json_object"}
        try:
            r = self._client.chat.completions.create(**kw)
        except Exception as e:  # noqa: BLE001
            if "response_format" in kw and "response_format" in str(e):
                self._json_ok = False
                return self.complete(system, user, attachments, json_mode)
            raise _maybe_transient(e) from e
        u = r.usage
        return LLMResponse(r.choices[0].message.content or "", getattr(u, "prompt_tokens", 0) or 0,
                           getattr(u, "completion_tokens", 0) or 0)


class OllamaProvider(OpenAICompatibleProvider):
    name = "ollama"

    def __init__(self, model: str, api_key: str | None = None, base_url: str | None = None, temperature: float = 0.0, **kw):
        super().__init__(model, api_key or "ollama", base_url or "http://localhost:11434/v1", temperature)


class AnthropicProvider(LLMProvider):
    name = "anthropic"
    supports_pdf = True

    def __init__(self, model: str, api_key: str | None, temperature: float = 0.0, **_):
        super().__init__(model, temperature)
        if not api_key:
            raise ProviderConfigError("Не задан ANTHROPIC_API_KEY")
        try:
            import anthropic
        except ImportError as e:
            raise ProviderConfigError("Не установлен пакет anthropic: pip install anthropic") from e
        self._client = anthropic.Anthropic(api_key=api_key)

    def complete(self, system, user, attachments=None, json_mode=True):
        content: list[dict] = []
        for a in attachments or []:
            kind = "document" if a.mime == "application/pdf" else "image"
            content.append({"type": kind, "source": {"type": "base64", "media_type": a.mime,
                                                     "data": base64.b64encode(a.data).decode()}})
        content.append({"type": "text", "text": user + ("\n\nОтветь только JSON-объектом." if json_mode else "")})
        try:
            r = self._client.messages.create(model=self.model, max_tokens=16000, temperature=self.temperature,
                                             system=system, messages=[{"role": "user", "content": content}])
        except Exception as e:  # noqa: BLE001
            raise _maybe_transient(e) from e
        text = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        return LLMResponse(text, r.usage.input_tokens, r.usage.output_tokens)


REGISTRY: dict[str, type[LLMProvider]] = {
    "gemini": GeminiProvider,
    "openai": OpenAICompatibleProvider,
    "anthropic": AnthropicProvider,
    "ollama": OllamaProvider,
}


def make_provider(name: str, model: str, api_key: str | None, base_url: str | None, temperature: float) -> LLMProvider:
    cls = REGISTRY.get(name)
    if cls is None:
        raise ProviderConfigError(f"Неизвестный провайдер «{name}». Доступны: {', '.join(REGISTRY)}")
    return cls(model=model, api_key=api_key, base_url=base_url, temperature=temperature)


def attachment(data: bytes, mime: str) -> Attachment:
    return Attachment(data=data, mime=mime)
