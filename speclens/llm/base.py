"""Порт LLM: любой провайдер реализует один метод complete()."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class LLMResponse:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class Attachment:
    data: bytes
    mime: str


class TransientError(Exception):
    """Ошибка, после которой есть смысл повторить запрос (429, 5xx, сеть)."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class QuotaExhausted(Exception):
    """Исчерпана суточная квота модели — повторы бессмысленны, нужна резервная модель."""


class ProviderConfigError(Exception):
    """Провайдер не настроен (нет ключа, нет пакета, неизвестное имя)."""


class LLMProvider(ABC):
    name: str = "base"
    supports_pdf: bool = False
    supports_images: bool = True

    def __init__(self, model: str, temperature: float = 0.0):
        self.model = model
        self.temperature = temperature

    @abstractmethod
    def complete(self, system: str, user: str, attachments: list[Attachment] | None = None,
                 json_mode: bool = True) -> LLMResponse:
        ...


@dataclass
class Usage:
    calls: int = 0
    cached: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    log: list[str] = field(default_factory=list)
    models: dict[str, int] = field(default_factory=dict)
