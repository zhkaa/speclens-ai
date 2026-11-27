import json
from pathlib import Path

import pytest

from speclens.config import Settings
from speclens.llm import LLM
from speclens.llm.base import LLMProvider, LLMResponse

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "docs" / "requirements.md"


class FakeProvider(LLMProvider):
    """Офлайн-провайдер для тестов: отвечает по схеме, которую просит конвейер."""

    name = "fake"

    def __init__(self):
        super().__init__("fake-model")
        self.calls = []

    def complete(self, system, user, attachments=None, json_mode=True):
        self.calls.append(user[:80])
        if attachments:
            return LLMResponse("# Распознанный документ\n\n* **Ф-1.** Система должна отправлять push в течение 60 секунд.", 10, 10)
        if '"title": "SegmentOut"' in user:
            return LLMResponse(json.dumps({"requirements": [
                {"doc_id": "Ф-2", "kind": "functional", "summary": "Месяц по дате покупки",
                 "quote": "Месяц определяется по дате совершения покупки в Алматы.", "line_start": 38, "line_end": 38},
                {"doc_id": None, "kind": "goal", "summary": "Цель", "quote": "Дать клиенту возможность узнать о достижении личного бюджета в момент покупки.",
                 "line_start": 23, "line_end": 23},
            ]}, ensure_ascii=False))
        if '"title": "ReqBatchOut"' in user:
            ids = [l.split()[1] for l in user.split("# Пакет на проверку")[1].splitlines() if l.startswith("- R-")]
            reviews = []
            for rid in ids:
                reviews.append({"requirement_id": rid, "checks": [{"criterion": "verifiable", "status": "ok", "comment": ""}],
                                "findings": []})
            reviews[0]["findings"] = [
                {"criterion": "correct", "severity": "critical", "title": "Противоречие с критерием приёмки",
                 "problem": "Ф-2 считает месяц по дате покупки, а критерий ожидает февраль.",
                 "recommendation": "Уточнить правило", "requirement_ids": [ids[0]],
                 "quotes": ["Месяц определяется по дате совершения покупки в Алматы", "Февральский счётчик вырос на 4 000 ₸"]},
                {"criterion": "complete", "severity": "major", "title": "Галлюцинация",
                 "problem": "Цитаты нет в документе", "recommendation": "-", "requirement_ids": [],
                 "quotes": ["Этой фразы в документе нет совсем и никогда не было"]},
            ]
            return LLMResponse(json.dumps({"reviews": reviews}, ensure_ascii=False))
        if '"title": "SetSkillOut"' in user:
            return LLMResponse("```json\n" + json.dumps({"checks": [{"criterion": "set_consistent", "status": "fail", "comment": "Есть противоречия"}],
                                                       "findings": []}, ensure_ascii=False) + "\n```")
        if '"title": "VerifyOut"' in user:
            ids = [l.split('"')[3] for l in user.splitlines() if l.strip().startswith('"id"')]
            return LLMResponse(json.dumps({"decisions": [{"id": i, "keep": True, "severity": "major", "reason": "ok"} for i in ids]}))
        if '"title": "VerdictOut"' in user:
            return LLMResponse(json.dumps({"ready_for_development": False, "ready_for_testing": False,
                                           "rationale": "Есть противоречия.", "fix_first": ["Исправить D-01"]}, ensure_ascii=False))
        return LLMResponse("{}")


@pytest.fixture
def fake_llm():
    return LLM(FakeProvider(), cache_dir=None, min_interval=0, max_retries=1)


@pytest.fixture
def settings():
    s = Settings.load()
    s.api_key = None
    s.cache = False
    return s
