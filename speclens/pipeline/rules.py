"""Детерминированные проверки (линтер требований).

Работают без LLM, дёшево и объяснимо. Результаты тоже проходят верификацию,
поэтому правила намеренно «чувствительные», а ложные срабатывания отсеивает верификатор.
"""

from __future__ import annotations

import re

from ..models import Finding, Requirement, Severity, SourceDocument
from .grounding import Grounder
from .segment import requirement_at

WEAK_WORDS = [
    (r"\bбыстр\w*", "«быстро» — не задано измеримое время"),
    (r"\bмгновенн\w*", "«мгновенно» — не задано измеримое время"),
    (r"\bв момент\b", "«в момент» — не задан допустимый интервал"),
    (r"\bсвоевременн\w*", "«своевременно» — не задан срок"),
    (r"\bудобн\w*", "«удобно» — субъективная оценка"),
    (r"\bинтуитивн\w*", "«интуитивно» — субъективная оценка"),
    (r"\bпо возможности\b", "«по возможности» — требование необязательно"),
    (r"\bпри необходимости\b", "«при необходимости» — не задано условие"),
    (r"\bи т\.\s?д\.|\bи т\.\s?п\.|\bи тому подобное\b|\bи др\.", "открытый перечень («и т.д.»)"),
    (r"\bоптимальн\w*", "«оптимально» — нет критерия"),
    (r"\bдостаточн\w*", "«достаточно» — нет критерия"),
    (r"\bкорректн\w*", "«корректно» — не определено, что считать корректным"),
    (r"\bкак правило\b|\bобычно\b", "допускает исключения без их описания"),
    (r"\bмаксимальн\w* быстр\w*|\bкак можно\b", "нет измеримого критерия"),
    (r"\bнадёжн\w*|\bнадежн\w*", "«надёжно» — нет метрики"),
    (r"\bэффективн\w*", "«эффективно» — нет метрики"),
    (r"\bгибк\w*", "«гибко» — нет критерия"),
    (r"\bи/или\b", "«и/или» — неясно, что из вариантов обязательно"),
]
PLACEHOLDER = re.compile(r"\b(TBD|TODO|tbc|XXX)\b|\?\?\?|заполня(ется|ются)\s+\w+|будет уточн\w*|уточняется|<\s*\.\.\.\s*>", re.I)
CHECKBOX = re.compile(r"Да\s*/\s*Нет")
MUTATING = re.compile(r"сохран|созда|изменен|удален|обновлен|\bsave|\bcreate|\bupdate|\bdelete|\bset[A-Z]", re.I)


class RuleEngine:
    def __init__(self, doc: SourceDocument, reqs: list[Requirement]):
        self.doc = doc
        self.reqs = reqs
        self.g = Grounder(doc)
        self.out: list[Finding] = []

    def add(self, criterion: str, severity: Severity, title: str, problem: str, rec: str, line_no: int,
            quote: str | None = None, scope: str = "requirement", conf: float = 0.7):
        loc = self.g.find(quote) if quote else None
        if loc is None:
            loc = self.g.line_location(line_no)
            if quote:
                loc.quote = quote
        self.out.append(Finding(scope=scope, criterion=criterion, severity=severity, title=title, problem=problem,
                                recommendation=rec, requirement_ids=requirement_at(self.reqs, loc), locations=[loc],
                                source="rule", confidence=conf))

    def req_lines(self) -> set[int]:
        s: set[int] = set()
        for r in self.reqs:
            if r.location.line_start is not None:
                s.update(range(r.location.line_start, (r.location.line_end or r.location.line_start) + 1))
        return s

    def run(self) -> list[Finding]:
        self.weak_words()
        self.placeholders()
        self.checklist()
        self.empty_tables()
        self.empty_sections()
        self.dash_values()
        self.versioning()
        self.http_semantics()
        self.money_units()
        self.priorities()
        return self.out

    # --- правила -------------------------------------------------------------
    def weak_words(self):
        lines = self.req_lines()
        for l in self.doc.lines:
            if lines and l.no not in lines:
                continue
            for pat, why in WEAK_WORDS:
                m = re.search(pat, l.text, re.I)
                if m:
                    frag = _sentence(l.text, m.start())
                    self.add("unambiguous", Severity.minor, f"Размытая формулировка: «{m.group(0)}»",
                             f"В формулировке используется {why}. Разные участники поймут требование по-разному, проверить его объективно нельзя.",
                             "Замените на измеримый критерий (число, единица, допуск, условие).", l.no, frag)

    def placeholders(self):
        for l in self.doc.lines:
            m = PLACEHOLDER.search(l.text)
            if m and not l.text.lstrip().startswith("#"):
                self.add("set_complete", Severity.major, "Раздел не заполнен (заглушка)",
                         f"Вместо содержания стоит заглушка «{m.group(0)}». Раздел «{l.section}» фактически пуст.",
                         "Заполните раздел до передачи в разработку или явно укажите, что он не требуется, и почему.",
                         l.no, l.text.strip(), scope="set", conf=0.85)

    def checklist(self):
        rows = [l for l in self.doc.lines if CHECKBOX.search(l.text) and l.text.strip().startswith("|")]
        if len(rows) >= 2:
            self.add("modifiable", Severity.major, "Чек-лист ревью не заполнен",
                     f"В таблице чек-листа {len(rows)} строк с вариантами «Да / Нет» без выбранного значения: ревью требований формально не проведено, согласование не подтверждено.",
                     "Проставьте результаты по каждому пункту чек-листа и укажите ответственных.", rows[0].no,
                     rows[0].text.strip(), scope="set", conf=0.9)

    def empty_tables(self):
        lines = self.doc.lines
        i = 0
        while i < len(lines):
            if lines[i].text.strip().startswith("|"):
                j = i
                while j < len(lines) and lines[j].text.strip().startswith("|"):
                    j += 1
                body = [l for l in lines[i + 2:j]]
                if body and all(not re.sub(r"[|\s:-]", "", l.text) for l in body):
                    self.add("set_complete", Severity.major, "Пустая таблица",
                             f"Таблица в разделе «{lines[i].section}» содержит только заголовок: «{lines[i].text.strip()}». Данные не заполнены.",
                             "Заполните таблицу (например, ответственных и подписи согласующих).", lines[i].no,
                             lines[i].text.strip(), scope="set", conf=0.9)
                i = j
            else:
                i += 1

    def empty_sections(self):
        lines = self.doc.lines
        for idx, l in enumerate(lines):
            m = re.match(r"^(#{2,6})\s", l.text)
            if not m:
                continue
            level = len(m.group(1))
            k = idx + 1
            while k < len(lines) and not lines[k].text.strip():
                k += 1
            nxt = lines[k].text if k < len(lines) else ""
            mn = re.match(r"^(#{1,6})\s", nxt)
            if k >= len(lines) or (mn and len(mn.group(1)) <= level):
                self.add("set_complete", Severity.major, "Пустой раздел",
                         f"Раздел «{l.text.strip('# ').strip()}» не содержит текста.",
                         "Заполните раздел или удалите его с пояснением.", l.no, l.text.strip(), scope="set", conf=0.85)

    def dash_values(self):
        for l in self.doc.lines:
            t = l.text.strip()
            if not t.startswith("|") or re.match(r"^\|\s*:?-{2,}", t):
                continue
            cells = [c.strip() for c in t.strip("|").split("|")]
            if len(cells) == 2 and cells[0] and re.fullmatch(r"[—\-–]|", cells[1].replace("`", "")):
                self.add("set_complete", Severity.minor, f"Не указано значение: {re.sub(r'[*`]', '', cells[0])}",
                         f"Поле «{re.sub(r'[*`]', '', cells[0])}» оставлено пустым («—»).",
                         "Укажите значение или явно отметьте «не применимо» с причиной.", l.no, t, scope="set")
            for c in cells[1:]:
                mm = re.search(r"(Prod|Production|Прод)\s*:\s*[—\-–]\s*$", c.replace("`", ""), re.I)
                if mm:
                    self.add("set_complete", Severity.major, "Не указан адрес Prod",
                             "Для промышленного окружения адрес не указан, интеграцию нельзя настроить и проверить.",
                             "Укажите Prod URL или порядок его получения.", l.no, t, scope="set")

    def versioning(self):
        txt = self.doc.text
        has_ver = re.search(r"(верси[яи]|version|ревизи[яи])\s*(документа)?\s*[:№]?\s*v?\d", txt, re.I)
        unfilled = re.search(r"(верси[яи][^.\n]{0,40}не заполнен|не заполнен[^.\n]{0,40}верси)", txt, re.I)
        if unfilled or not has_ver:
            line = next((l for l in self.doc.lines if re.search(r"верси", l.text, re.I)), self.doc.lines[0])
            self.add("modifiable", Severity.major, "Не указаны версия и дата документа",
                     "У документа нет зафиксированной версии и даты: невозможно понять, какая редакция согласована и что изменилось.",
                     "Добавьте лист изменений: версия, дата, автор, описание правки.", line.no, line.text.strip(), scope="set", conf=0.85)

    def http_semantics(self):
        lines = self.doc.lines
        for idx, l in enumerate(lines):
            if re.search(r"\bGET\b", l.text) and not re.search(r"curl", l.text, re.I):
                window = " ".join(x.text for x in lines[max(0, idx - 12): idx + 12])
                if MUTATING.search(window):
                    self.add("appropriate", Severity.critical, "Изменение данных через GET",
                             "Метод сохраняет/изменяет состояние, но описан как HTTP GET. GET по стандарту безопасен и идемпотентен: запросы кэшируются, повторяются прокси и браузером, параметры попадают в логи и историю.",
                             "Используйте POST/PUT (или PATCH) с телом запроса; параметры — в теле, а не в query.",
                             l.no, l.text.strip(), scope="set", conf=0.85)
                    break

    def money_units(self):
        minor = next((l for l in self.doc.lines if re.search(r"тиын|копе[ейк]|cents?\b", l.text, re.I)), None)
        major = re.search(r"тенге|₸|рубл|\bKZT\b", self.doc.text, re.I)
        if minor and major:
            self.add("set_consistent", Severity.major, "Суммы в разных единицах",
                     "В документе одновременно используются минорные (тиыны) и основные (тенге) денежные единицы. При сравнении расходов с порогом возможна ошибка в 100 раз, если преобразование не описано.",
                     "Зафиксируйте единую единицу хранения и правило конвертации и округления.", minor.no,
                     _sentence(minor.text, re.search(r"тиын|копе|cent", minor.text, re.I).start()), scope="set", conf=0.75)

    def priorities(self):
        if not re.search(r"приоритет|priority|\bmust\b|\bshould\b|moscow|критичност", self.doc.text, re.I):
            first = next((r for r in self.reqs if r.kind == "functional"), None)
            line = first.location.line_start if first and first.location.line_start else 1
            self.add("ranked", Severity.minor, "Нет приоритетов требований",
                     "Ни одному требованию не присвоены приоритет и стабильность (IEEE 830 §4.3.5): при сокращении объёма неясно, что реализовать в первую очередь.",
                     "Добавьте приоритет (Must/Should/Could) и признак стабильности каждому требованию.", line,
                     None, scope="set", conf=0.7)


def _sentence(text: str, pos: int) -> str:
    """Вырезает предложение вокруг позиции — для цитаты."""
    clean = text
    start = max(clean.rfind(". ", 0, pos), clean.rfind("|", 0, pos))
    start = 0 if start < 0 else start + 1
    end_candidates = [i for i in (clean.find(". ", pos), clean.find("|", pos)) if i >= 0]
    end = min(end_candidates) if end_candidates else len(clean)
    return clean[start:end + 1].strip(" |*")


def run_rules(doc: SourceDocument, reqs: list[Requirement]) -> list[Finding]:
    return RuleEngine(doc, reqs).run()
