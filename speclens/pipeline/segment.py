"""Гибридная нарезка требований: детерминированный разбор + LLM, с проверкой цитат."""

from __future__ import annotations

import re
from typing import Callable

from ..llm import LLM
from ..models import Location, Requirement, SourceDocument
from ..skills import Skill
from .grounding import Grounder, norm
from .schemas import SegItem, SegmentOut

# Идентификаторы вида Ф-1, ФТ-2, FR-3, NFR-1, REQ-12, BR-4, US-7, TR-1
ID_RE = re.compile(r"(?<![\w-])((?:Ф|ФТ|НФТ|БТ|FR|NFR|REQ|BR|US|TR|SR|UC)[-.]?\d+(?:\.\d+)*)(?![\w])", re.I)


def deterministic_candidates(doc: SourceDocument) -> list[SegItem]:
    """Пункты с явными идентификаторами и строки таблиц критериев приёмки — без LLM."""
    out: list[SegItem] = []
    seen: set[str] = set()
    for line in doc.lines:
        t = line.text.strip()
        if not t or t.startswith("#"):
            continue
        m = ID_RE.search(t[:40])
        if m and re.match(r"^[*\-•\d.\s]*\**\s*" + re.escape(m.group(1)), t):
            did = m.group(1).rstrip(".")
            if did.lower() in seen:
                continue
            seen.add(did.lower())
            body = re.sub(r"^[*\-•\s]*\**\s*" + re.escape(m.group(1)) + r"\.?\**\.?\s*", "", t)
            out.append(SegItem(doc_id=did, kind="functional", summary=body[:120], quote=body[:200] or t,
                               line_start=line.no, line_end=line.no))
        elif re.search(r"критери[ия]\s+приемк|критери[ия]\s+приёмк|acceptance", line.section, re.I) and t.startswith("|") \
                and not re.match(r"^\|\s*:?-{2,}", t):
            cells = [c.strip() for c in t.strip("|").split("|")]
            if any(re.search(r"исходн|действие|ожидаем|given|when|then", c, re.I) for c in cells) and line.no == _first_table_row(doc, line.no):
                continue
            out.append(SegItem(doc_id=None, kind="acceptance", summary=" → ".join(c for c in cells if c)[:160],
                               quote=cells[0] if cells and cells[0] else t, line_start=line.no, line_end=line.no))
    return out


def _first_table_row(doc: SourceDocument, no: int) -> int:
    i = no
    by_no = {l.no: l for l in doc.lines}
    while i - 1 in by_no and by_no[i - 1].text.strip().startswith("|"):
        i -= 1
    return i


def _overlaps(a: SegItem, b: SegItem) -> bool:
    return not (a.line_end < b.line_start or b.line_end < a.line_start)


def segment(doc: SourceDocument, llm: LLM | None, skill: Skill, log: Callable[[str], None]) -> tuple[list[Requirement], str]:
    grounder = Grounder(doc)
    det = deterministic_candidates(doc)
    log(f"Детерминированный разбор: найдено {len(det)} пунктов с идентификаторами и строк критериев приёмки")

    items: list[SegItem] = []
    method = "deterministic"
    if llm is not None:
        try:
            out = llm.structured(skill.render(), f"# Документ «{doc.name}»\n\n{doc.numbered()}", SegmentOut)
            items = out.requirements
            method = "hybrid"
            log(f"LLM-нарезка: выделено {len(items)} требований")
        except Exception as e:  # noqa: BLE001
            log(f"LLM-нарезка не удалась ({e}); используется детерминированный разбор")

    # гибрид: всё, что нашёл детерминированный разбор и пропустила модель, добавляем
    llm_ids = {norm(i.doc_id) for i in items if i.doc_id}
    added = 0
    for d in det:
        if d.doc_id and norm(d.doc_id) in llm_ids:
            continue
        if not d.doc_id and any(_overlaps(d, i) for i in items):
            continue
        items.append(d)
        added += 1
    if items and added and method == "hybrid":
        log(f"Добавлено {added} пунктов, пропущенных моделью (контроль полноты нарезки)")
    if not items:
        items = _fallback_paragraphs(doc)
        method = "paragraphs"

    reqs: list[Requirement] = []
    for it in sorted(items, key=lambda x: (x.line_start, x.line_end)):
        loc = grounder.find(it.quote)
        if loc is None:
            loc = grounder.line_location(it.line_start, it.line_end)
            loc.verified = False
            loc.quote = it.quote
        elif not (it.line_start - 3 <= (loc.line_start or 0) <= it.line_end + 3):
            # цитата найдена, но далеко от заявленных строк — доверяем тексту, а не номерам
            pass
        reqs.append(Requirement(id="", doc_id=it.doc_id, kind=it.kind, summary=it.summary.strip(), location=loc))

    # убрать дубли (одна и та же строка и тот же id)
    uniq: list[Requirement] = []
    for r in reqs:
        if any(u.location.line_start == r.location.line_start and norm(u.location.quote) == norm(r.location.quote) for u in uniq):
            continue
        uniq.append(r)
    for i, r in enumerate(uniq, start=1):
        r.id = f"R-{i:02d}"
    return uniq, method


def _fallback_paragraphs(doc: SourceDocument) -> list[SegItem]:
    """Последний рубеж: каждое содержательное предложение с модальными словами — требование."""
    out = []
    for l in doc.lines:
        t = l.text.strip()
        if len(t) > 25 and not t.startswith(("#", "|")) and re.search(
                r"\b(должен|должна|должны|обязан|необходимо|требуется|shall|must|should|будет|может)\b", t, re.I):
            out.append(SegItem(doc_id=None, kind="other", summary=t[:120], quote=t[:200], line_start=l.no, line_end=l.no))
    return out


def requirement_digest(reqs: list[Requirement]) -> str:
    return "\n".join(
        f"- {r.id}" + (f" [{r.doc_id}]" if r.doc_id else "") + f" ({r.kind}, {r.location.ref}): «{r.location.quote}»"
        for r in reqs)


def requirement_at(reqs: list[Requirement], loc: Location) -> list[str]:
    if loc.line_start is None:
        return []
    return [r.id for r in reqs if r.location.line_start is not None
            and r.location.line_start <= loc.line_start <= (r.location.line_end or r.location.line_start)]
