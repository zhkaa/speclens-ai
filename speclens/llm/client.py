"""Надёжная обёртка над провайдером: кэш, пауза между запросами, ретраи, разбор и валидация JSON."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Callable, TypeVar

from pydantic import BaseModel, ValidationError

from .base import Attachment, LLMProvider, LLMResponse, QuotaExhausted, TransientError, Usage

T = TypeVar("T", bound=BaseModel)


class LLMError(Exception):
    pass


def extract_json(text: str):
    """Достаёт JSON из ответа модели, даже если он обёрнут в ```json ... ``` или окружён текстом."""
    s = text.strip().lstrip("﻿")
    try:
        return json.loads(s)  # чистый JSON (внутри строк могут быть ``` из цитат документа)
    except json.JSONDecodeError:
        pass
    # обёртка ```json ... ``` — только если ответ ею начинается
    m = re.match(r"^```(?:json)?\s*(.*)```\s*$", s, re.S)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            s = m.group(1).strip()
    starts = [i for i in (s.find("{"), s.find("[")) if i >= 0]
    if not starts:
        raise json.JSONDecodeError("JSON не найден в ответе модели", s, 0)
    start = min(starts)
    end = max(s.rfind("}"), s.rfind("]"))
    return json.loads(s[start:end + 1])


class LLM:
    def __init__(self, provider: LLMProvider, cache_dir: Path | None = None, min_interval: float = 0,
                 max_retries: int = 5, on_event: Callable[[str], None] | None = None,
                 fallback: LLMProvider | list[LLMProvider] | None = None):
        self.provider = provider
        # цепочка резервных моделей: квота бесплатного тарифа считается отдельно для каждой модели
        self.fallbacks: list[LLMProvider] = [f for f in (fallback if isinstance(fallback, list) else [fallback]) if f]
        self._switch_lock = threading.Lock()
        self.cache_dir = cache_dir
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.usage = Usage()
        self.on_event = on_event or (lambda _m: None)
        self._last = 0.0
        self._lock = threading.Lock()
        if cache_dir:
            cache_dir.mkdir(parents=True, exist_ok=True)

    @property
    def name(self) -> str:
        return self.provider.name

    @property
    def model(self) -> str:
        return self.provider.model

    # ------------------------------------------------------------------ raw
    def _key(self, system: str, user: str, atts: list[Attachment] | None, json_mode: bool,
             provider: LLMProvider | None = None) -> str:
        prov = provider or self.provider
        h = hashlib.sha256()
        for part in (prov.name, prov.model, str(prov.temperature), system, user, str(json_mode)):
            h.update(part.encode("utf-8"))
            h.update(b"\x00")
        for a in atts or []:
            h.update(hashlib.sha256(a.data).digest())
        return h.hexdigest()[:32]

    def complete(self, system: str, user: str, attachments: list[Attachment] | None = None,
                 json_mode: bool = True, use_cache: bool = True) -> LLMResponse:
        if use_cache and self.cache_dir:
            # ответ, уже полученный от основной или резервной модели, берём из кэша (воспроизводимость)
            for prov in [self.provider, *self.fallbacks]:
                cpath = self.cache_dir / f"{self._key(system, user, attachments, json_mode, prov)}.json"
                if cpath.exists():
                    try:
                        d = json.loads(cpath.read_text("utf-8"))
                        self.usage.cached += 1
                        self.usage.tokens_in += d.get("tokens_in", 0)
                        self.usage.tokens_out += d.get("tokens_out", 0)
                        self.usage.models[prov.model] = self.usage.models.get(prov.model, 0) + 1
                        return LLMResponse(d["text"], d.get("tokens_in", 0), d.get("tokens_out", 0))
                    except Exception:  # noqa: BLE001
                        pass
        while True:
            current = self.provider
            try:
                return self._complete(system, user, attachments, json_mode, use_cache)
            except (LLMError, QuotaExhausted) as e:
                with self._switch_lock:
                    if self.provider is current:  # другой поток мог уже переключить модель
                        if not self.fallbacks:
                            raise LLMError(str(e)) from e
                        nxt = self.fallbacks.pop(0)
                        self.on_event(f"Модель {current.model} недоступна ({'квота исчерпана' if isinstance(e, QuotaExhausted) else 'не отвечает'}) — переключаюсь на {nxt.model}")
                        self.provider = nxt

    def _complete(self, system: str, user: str, attachments: list[Attachment] | None,
                  json_mode: bool, use_cache: bool) -> LLMResponse:
        key = self._key(system, user, attachments, json_mode)
        cpath = self.cache_dir / f"{key}.json" if self.cache_dir else None
        if use_cache and cpath and cpath.exists():
            try:
                d = json.loads(cpath.read_text("utf-8"))
                self.usage.cached += 1
                self.usage.tokens_in += d.get("tokens_in", 0)
                self.usage.tokens_out += d.get("tokens_out", 0)
                self.usage.models[self.provider.model] = self.usage.models.get(self.provider.model, 0) + 1
                return LLMResponse(d["text"], d.get("tokens_in", 0), d.get("tokens_out", 0))
            except Exception:  # noqa: BLE001
                pass

        delay = 5.0
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            with self._lock:
                wait = self.min_interval - (time.monotonic() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.monotonic()
            try:
                r = self.provider.complete(system, user, attachments, json_mode)
                self.usage.calls += 1
                self.usage.tokens_in += r.tokens_in
                self.usage.tokens_out += r.tokens_out
                self.usage.models[self.provider.model] = self.usage.models.get(self.provider.model, 0) + 1
                if cpath:
                    cpath.write_text(json.dumps({"text": r.text, "tokens_in": r.tokens_in, "tokens_out": r.tokens_out},
                                                ensure_ascii=False), "utf-8")
                return r
            except TransientError as e:
                last_err = e
                if attempt == self.max_retries:
                    break
                pause = min(e.retry_after or delay, 90)
                short = str(e).split("{")[0].strip()
                self.on_event(f"{self.provider.model}: временно недоступна ({short}). Повтор {attempt}/{self.max_retries - 1} через {pause:.0f} с")
                time.sleep(pause)
                delay = min(delay * 2, 60)
        raise LLMError(f"Модель {self.provider.model} не ответила после {self.max_retries} попыток: {str(last_err)[:300]}")

    # ------------------------------------------------------------------ structured
    def _remember(self, system: str, prompt: str, attachments: list[Attachment] | None, resp: LLMResponse):
        """Исправленный ответ кладём в кэш исходного запроса: повторный прогон воспроизводится без обращений к модели."""
        if not self.cache_dir:
            return
        cpath = self.cache_dir / f"{self._key(system, prompt, attachments, True)}.json"
        cpath.write_text(json.dumps({"text": resp.text, "tokens_in": resp.tokens_in, "tokens_out": resp.tokens_out},
                                    ensure_ascii=False), "utf-8")

    def structured(self, system: str, user: str, schema: type[T], attachments: list[Attachment] | None = None) -> T:
        """Запрос со строгой схемой ответа. При невалидном JSON модель получает ошибку и исправляет ответ."""
        schema_txt = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        prompt = f"{user}\n\n## Формат ответа\nВерни ТОЛЬКО один JSON-объект, валидный по JSON Schema:\n```json\n{schema_txt}\n```"
        resp = self.complete(system, prompt, attachments)
        for attempt in range(2):
            try:
                out = schema.model_validate(extract_json(resp.text))
                if attempt == 1:
                    self._remember(system, prompt, attachments, resp)
                return out
            except (ValidationError, json.JSONDecodeError, ValueError) as e:
                if attempt == 1:
                    raise LLMError(f"Модель вернула ответ не по схеме {schema.__name__}: {e}") from e
                self.on_event(f"Ответ модели не прошёл валидацию схемы {schema.__name__}, прошу исправить")
                fix = (f"{prompt}\n\n## Твой предыдущий ответ невалиден\nОшибка: {str(e)[:1500]}\n"
                       f"Предыдущий ответ:\n{resp.text[:6000]}\n\nИсправь и верни только валидный JSON.")
                resp = self.complete(system, fix, attachments, use_cache=False)
        raise LLMError("unreachable")
