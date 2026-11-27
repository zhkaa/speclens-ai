"""Привязка цитат к тексту документа.

Каждая цитата, которую вернула модель, ищется в исходном тексте. Если цитаты нет в документе,
она считается галлюцинацией и не попадает в отчёт без пометки. Это гарантирует требование ТЗ:
«каждое нарушение ссылается на конкретное место».
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from ..models import Location, SourceDocument

_TRANS = str.maketrans({"ё": "е", "Ё": "Е", "«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "’": "'",
                        "‘": "'", "—": "-", "–": "-", "−": "-", " ": " "})


def norm(s: str) -> str:
    s = s.translate(_TRANS).lower()
    s = re.sub(r"[*_`#>|\\]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


class Grounder:
    def __init__(self, doc: SourceDocument):
        self.doc = doc
        self.buf = ""
        self.owner: list[int] = []  # индекс символа в buf -> индекс строки в doc.lines
        for idx, line in enumerate(doc.lines):
            n = norm(line.text)
            if not n:
                continue
            if self.buf:
                self.buf += " "
                self.owner.append(idx)
            self.buf += n
            self.owner.extend([idx] * len(n))
        self.lines_norm = [norm(l.text) for l in doc.lines]

    def _loc(self, i0: int, i1: int, quote: str) -> Location:
        a = self.doc.lines[i0]
        b = self.doc.lines[i1]
        return Location(section=a.section, line_start=a.no, line_end=b.no, quote=quote.strip(), verified=True)

    def find(self, quote: str) -> Location | None:
        q = norm(quote.strip().strip('"').strip("…").strip("..."))
        if len(q) < 3:
            return None
        pos = self.buf.find(q)
        if pos < 0 and len(q) > 80:
            # длинная цитата: ищем по началу и концу
            p1 = self.buf.find(q[:60])
            if p1 >= 0:
                p2 = self.buf.find(q[-40:], p1)
                if p2 >= 0 and p2 - p1 < len(q) * 2:
                    return self._loc(self.owner[p1], self.owner[min(p2 + 39, len(self.owner) - 1)], quote)
        if pos >= 0:
            end = min(pos + len(q) - 1, len(self.owner) - 1)
            return self._loc(self.owner[pos], self.owner[end], quote)
        return self._fuzzy(q, quote)

    def _fuzzy(self, q: str, quote: str) -> Location | None:
        best, best_i, best_span = 0.0, -1, 1
        n = len(self.lines_norm)
        for i in range(n):
            if not self.lines_norm[i]:
                continue
            for span in (1, 2, 3):
                if i + span > n:
                    break
                cand = " ".join(x for x in self.lines_norm[i:i + span] if x)
                if len(cand) < len(q) * 0.5:
                    continue
                sm = SequenceMatcher(None, q, cand, autojunk=False)
                # доля цитаты, совпавшая с кандидатом
                match = sum(b.size for b in sm.get_matching_blocks()) / max(len(q), 1)
                if match > best:
                    best, best_i, best_span = match, i, span
        if best >= 0.85:
            return self._loc(best_i, best_i + best_span - 1, quote)
        return None

    def line_location(self, line_no: int, line_end: int | None = None) -> Location:
        line = next((l for l in self.doc.lines if l.no == line_no), None)
        return Location(section=line.section if line else "", line_start=line_no, line_end=line_end or line_no,
                        quote=(line.text.strip() if line else ""), verified=line is not None)
