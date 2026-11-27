"""Надёжность обращения к модели: разбор JSON и цепочка резервных моделей."""

import pytest

from speclens.llm import LLM, LLMError, extract_json
from speclens.llm.base import LLMProvider, LLMResponse, QuotaExhausted


class Stub(LLMProvider):
    name = "stub"

    def __init__(self, model, fail=None):
        super().__init__(model)
        self.fail, self.calls = fail, 0

    def complete(self, system, user, attachments=None, json_mode=True):
        self.calls += 1
        if self.fail:
            raise self.fail
        return LLMResponse('{"ok": "%s"}' % self.model, 1, 1)


def test_extract_json_ignores_code_fences_inside_strings():
    text = r'{"quote": "```json\n{\"message\": 1}\n```", "n": 2}'
    assert extract_json(text)["n"] == 2
    assert extract_json("```json\n{\"a\": 1}\n```") == {"a": 1}
    assert extract_json("Ответ: {\"a\": 3} готово") == {"a": 3}


def test_fallback_chain_skips_models_with_exhausted_quota():
    main = Stub("main", QuotaExhausted("daily quota"))
    second = Stub("second", QuotaExhausted("daily quota"))
    third = Stub("third")
    events = []
    llm = LLM(main, fallback=[second, third], max_retries=1, on_event=events.append)
    assert llm.complete("s", "u").text == '{"ok": "third"}'
    assert llm.provider is third and main.calls == 1 and second.calls == 1
    assert len([e for e in events if "переключаюсь" in e]) == 2
    llm.complete("s", "u2")  # следующие запросы сразу идут в рабочую модель
    assert main.calls == 1 and third.calls == 2


def test_all_models_exhausted_raises_clear_error():
    llm = LLM(Stub("main", QuotaExhausted("q")), fallback=[Stub("b", QuotaExhausted("q"))], max_retries=1)
    with pytest.raises(LLMError):
        llm.complete("s", "u")
