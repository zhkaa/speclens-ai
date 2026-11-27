"""Конфигурация из .env / переменных окружения."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# Резервная модель на случай перегрузки (503) или исчерпанной суточной квоты основной
DEFAULT_FALLBACK = {"gemini": "gemini-3.5-flash,gemini-3.8-flash,gemini-3.5-flash-lite"}

DEFAULT_MODELS = {
    "gemini": "gemini-4-hydrogen",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-4-5",
    "ollama": "qwen2.5:7b",
}


@dataclass
class Settings:
    provider: str
    model: str
    api_key: str | None
    base_url: str | None
    temperature: float
    min_interval: float
    max_retries: int
    cache: bool
    cache_dir: Path
    fallback_model: str | None = None

    @classmethod
    def load(cls, provider: str | None = None, model: str | None = None) -> "Settings":
        load_dotenv(ROOT / ".env")
        load_dotenv()  # .env в текущей папке, если запускают не из корня
        prov = (provider or os.getenv("LLM_PROVIDER") or "gemini").strip().lower()
        p = prov.upper()
        key = os.getenv(f"{p}_API_KEY") or None
        if prov == "gemini":
            key = key or os.getenv("GOOGLE_API_KEY")
        base = os.getenv(f"{p}_BASE_URL") or None
        mdl = model or os.getenv(f"{p}_MODEL") or DEFAULT_MODELS.get(prov, "")
        return cls(
            provider=prov,
            model=mdl,
            api_key=key,
            base_url=base,
            temperature=float(os.getenv("LLM_TEMPERATURE", "0")),
            min_interval=float(os.getenv("LLM_MIN_INTERVAL", "4" if prov == "gemini" else "0")),
            max_retries=int(os.getenv("LLM_MAX_RETRIES", "5")),
            cache=os.getenv("LLM_CACHE", "1") not in ("0", "false", "no"),
            cache_dir=ROOT / ".speclens_cache",
            fallback_model=(os.getenv(f"{p}_FALLBACK_MODEL") or DEFAULT_FALLBACK.get(prov)) if not model else os.getenv(f"{p}_FALLBACK_MODEL"),
        )
