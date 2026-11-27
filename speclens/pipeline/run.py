"""Оркестратор конвейера проверки.

ingest → segment (hybrid) → rules → requirement skills → set skills → grounding → verifier → verdict
"""

from __future__ import annotations

import json
import re
import subprocess
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Callable

from .. import __version__, criteria as C
from ..config import ROOT, Settings
from ..ingest import load_document
from ..llm import LLM, Attachment, LLMError, build_llm
from ..models import (CriterionCheck, Diagnostic, DiagLevel, Finding, Location, Passport, Report,
                      RequirementReview, SetCheck, Severity, SourceDocument, Status, Verdict)
from ..skills import Skill, by_stage, load_skills, one
from .grounding import Grounder, norm
from .rules import run_rules
from .schemas import RawFinding, ReqBatchOut, SetSkillOut, VerdictOut, VerifyOut
from .segment import requirement_at, requirement_digest, segment

EventFn = Callable[[str, str, float], None]
BATCH = 8
CONCURRENCY = max(1, int(os.getenv("LLM_CONCURRENCY", "2")))
SEV_ORDER = {"critical": 0, "major": 1, "minor": 2}
STATUS_ORDER = {"fail": 0, "warn": 1, "ok": 2, "na": 3}

BASE_SYSTEM = (
    "Ты — модуль агента SpecLens AI для статического ревью требований по ISO/IEC/IEEE 29148:2018 и IEEE 830-1998. "
    "Работаешь только с текстом документа, ничего не придумываешь. Все цитаты — дословные подстроки документа. "
    "Все тексты ответа — на русском языке."
)


def agent_version() -> str:
    try:
        out = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"], cwd=ROOT, capture_output=True,
                             text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return f"{__version__} ({out.stdout.strip()})"
    except Exception:  # noqa: BLE001
        pass
    return __version__


class Pipeline:
    def __init__(self, settings: Settings, on_event: EventFn | None = None, llm: LLM | None = None):
        self.settings = settings
        self.emit = on_event or (lambda s, m, p: None)
        self.skills: list[Skill] = load_skills()
        self.llm = llm
        self.llm_error: str | None = None
        if self.llm is None:
            try:
                self.llm = build_llm(settings, on_event=lambda m: self.emit("llm", m, -1))
            except Exception as e:  # noqa: BLE001
                self.llm_error = str(e)

    # ------------------------------------------------------------------ helpers
    def log(self, stage: str, msg: str, pct: float = -1):
        self.emit(stage, msg, pct)

    def _ocr(self, parts):
        if self.llm is None:
            raise RuntimeError(self.llm_error or "LLM не настроена")
        atts = [Attachment(d, m) for d, m in parts]
        resp = self.llm.complete(
            BASE_SYSTEM,
            "Распознай весь текст документа на изображениях/страницах. Сохрани структуру в Markdown: заголовки (#), "
            "списки (*), таблицы (| ... |). Ничего не добавляй и не исправляй. Верни только текст документа.",
            atts, json_mode=False)
        return resp.text

    # ------------------------------------------------------------------ main
    def run(self, path: str) -> Report:
        t0 = time.monotonic()
        started = datetime.now().astimezone()
        self.log("ingest", f"Чтение документа {path}", 2)
        doc = load_document(path, ocr=self._ocr if self.llm else None)
        for d in doc.diagnostics:
            self.log("ingest", f"[{d.level.value}] {d.message}")

        passport = Passport(
            document_name=doc.name, document_path=str(path), document_format=doc.format,
            document_sha256=doc.sha256 or "—", run_started=started,
            provider=self.settings.provider, model=self.settings.model, agent_version=agent_version(),
            extracted_by=doc.extracted_by)
        report = Report(passport=passport, diagnostics=list(doc.diagnostics), source_lines=doc.lines)

        fatal = [d for d in doc.diagnostics if d.level == DiagLevel.error]
        if fatal or not doc.readable:
            report.status = "unreadable"
            report.verdict = Verdict(
                ready_for_development=False, ready_for_testing=False, label="Документ не может быть проверен",
                rationale="Агент не смог извлечь текст требований: " + "; ".join(d.message for d in fatal or doc.diagnostics),
                fix_first=["Проверьте, что файл не повреждён и содержит текст (или качественный скан).",
                           "Сохраните документ в PDF/DOCX/MD и запустите проверку повторно."])
            return self._finish(report, t0)

        if self.llm is None:
            report.diagnostics.append(Diagnostic(level=DiagLevel.warning, code="llm_unavailable",
                                                 message=f"Модель недоступна: {self.llm_error}. Выполнены только детерминированные проверки."))
            self.log("llm", f"Модель недоступна: {self.llm_error}")

        try:
            self._review(doc, report)
        except LLMError as e:
            report.status = "partial"
            report.diagnostics.append(Diagnostic(level=DiagLevel.error, code="llm_failed",
                                                 message=f"Проверка моделью прервана: {e}. В отчёте результаты завершённых этапов."))
            self.log("llm", f"Ошибка модели: {e}")
            self._finalize(doc, report, [], verified=False)
        return self._finish(report, t0)

    def _finish(self, report: Report, t0: float) -> Report:
        p = report.passport
        p.run_finished = datetime.now().astimezone()
        p.duration_sec = round(time.monotonic() - t0, 1)
        if self.llm:
            p.llm_calls, p.tokens_in, p.tokens_out = self.llm.usage.calls + self.llm.usage.cached, self.llm.usage.tokens_in, self.llm.usage.tokens_out
            p.llm_cached = self.llm.usage.cached
            used = self.llm.usage.models
            if used:
                p.model = ", ".join(f"{m} ({n} запр.)" if len(used) > 1 else m for m, n in used.items())
        # оценка ручного ревью: ~20 мин на набор + ~4 мин на требование
        report.manual_review_minutes = 20 + 4 * len(report.requirements) if report.requirements else 0
        self.log("done", "Проверка завершена", 100)
        return report

    # ------------------------------------------------------------------ stages
    def _review(self, doc: SourceDocument, report: Report):
        llm = self.llm
        reqs, method = segment(doc, llm, one(self.skills, "segment"), lambda m: self.log("segment", m))
        report.requirements = reqs
        self.log("segment", f"Нарезка завершена ({method}): {len(reqs)} требований", 15)

        rule_findings = run_rules(doc, reqs)
        self.log("rules", f"Детерминированные правила: {len(rule_findings)} срабатываний", 20)
        self._raw: list[Finding] = list(rule_findings)
        self._req_checks: dict[str, list[CriterionCheck]] = {}
        self._set_checks: dict[str, list[CriterionCheck]] = {}

        if llm is None:
            self._finalize(doc, report, [], verified=False)
            return

        context = f"# Документ «{doc.name}» (строки пронумерованы)\n\n{doc.numbered()}"
        g = Grounder(doc)

        # Запросы по пакетам требований и по скилам набора независимы — выполняем параллельно
        # (LLM-клиент сам выдерживает паузу между стартами запросов для лимитов бесплатного тарифа).
        skill = one(self.skills, "requirement")
        req_sys = BASE_SYSTEM + "\n\n" + skill.render(criteria=C.as_prompt(C.REQUIREMENT_CRITERIA))
        batches = [reqs[i:i + BATCH] for i in range(0, len(reqs), BATCH)]
        jobs: list[tuple[str, object, str, str, type]] = []
        for batch in batches:
            user = (f"{context}\n\n# Все требования (для контекста)\n{requirement_digest(reqs)}\n\n"
                    f"# Пакет на проверку\nПроверь КАЖДОЕ из требований: {', '.join(r.id for r in batch)}.\n"
                    f"{requirement_digest(batch)}\n\nКлючи критериев: {', '.join(c.key for c in C.REQUIREMENT_CRITERIA)}.")
            jobs.append(("req", batch, req_sys, user, ReqBatchOut))

        has_api = bool(re.search(r"\b(GET|POST|PUT|PATCH|DELETE)\b|REST|endpoint|эндпоинт|/api/|Request URL", doc.text, re.I))
        set_skills = [s for s in by_stage(self.skills, "set") if not (s.applies_when == "api" and not has_api)]
        for s in set_skills:
            crit = [C.ALL[k] for k in s.criteria if k in C.ALL] or C.SET_CRITERIA
            user = (f"{context}\n\n# Выделенные требования\n{requirement_digest(reqs)}\n\n"
                    f"Ключи критериев для поля criterion: {', '.join(c.key for c in crit)} "
                    f"(для дефекта отдельного требования допустимы и {', '.join(c.key for c in C.REQUIREMENT_CRITERIA)}).")
            jobs.append(("set", s, BASE_SYSTEM + "\n\n" + s.render(criteria=C.as_prompt(crit)), user, SetSkillOut))

        def label(job):
            kind, obj = job[0], job[1]
            return f"пакет требований {obj[0].id}–{obj[-1].id}" if kind == "req" else f"набор: {obj.title}"

        results: dict[int, object] = {}
        done = 0
        self.log("requirements", f"Запущено {len(jobs)} проверок ({len(batches)} пакетов требований, {len(set_skills)} скилов набора), "
                                 f"параллельно до {CONCURRENCY}", 20)
        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            futs = {pool.submit(llm.structured, j[2], j[3], j[4]): i for i, j in enumerate(jobs)}
            for fut in as_completed(futs):
                i = futs[fut]
                results[i] = fut.result()  # LLMError пробрасывается — отчёт станет частичным
                done += 1
                stage = "requirements" if jobs[i][0] == "req" else "set"
                self.log(stage, f"Готово: {label(jobs[i])} ({done}/{len(jobs)})", 20 + 60 * done / len(jobs))

        for i, job in enumerate(jobs):
            out = results[i]
            if job[0] == "req":
                for rv in out.reviews:
                    self._req_checks[rv.requirement_id] = [
                        CriterionCheck(criterion=c.criterion, status=Status(c.status), comment=c.comment) for c in rv.checks]
                    for f in rv.findings:
                        if rv.requirement_id not in f.requirement_ids:
                            f.requirement_ids.insert(0, rv.requirement_id)
                        self._raw.append(self._to_finding(f, g, reqs, "requirement", skill.name))
            else:
                for c in out.checks:
                    if c.criterion in C.ALL:
                        self._set_checks.setdefault(c.criterion, []).append(
                            CriterionCheck(criterion=c.criterion, status=Status(c.status), comment=c.comment))
                for f in out.findings:
                    self._raw.append(self._to_finding(f, g, reqs, "set", job[1].name))

        self.log("verify", f"Привязка цитат и дедупликация: {len(self._raw)} замечаний", 82)
        candidates = self._ground_and_dedup(self._raw)
        self.log("verify", f"Верификация {len(candidates)} замечаний независимым проходом", 85)
        kept = self._verify(doc, candidates)
        self._finalize(doc, report, kept, verified=True)

        self.log("verdict", "Формирование итогового заключения", 95)
        report.verdict = self._verdict(report)

    # ------------------------------------------------------------------ helpers
    def _to_finding(self, f: RawFinding, g: Grounder, reqs, scope: str, skill: str) -> Finding:
        locs: list[Location] = []
        for q in f.quotes:
            loc = g.find(q)
            if loc:
                locs.append(loc)
        rids = [r for r in f.requirement_ids if any(x.id == r for x in reqs)]
        for loc in locs:
            for rid in requirement_at(reqs, loc):
                if rid not in rids:
                    rids.append(rid)
        if not locs and f.quotes:
            # все цитаты отсутствуют в документе — замечание не подтверждено текстом, отбрасываем
            return Finding(scope=scope, criterion=f.criterion, severity=Severity(f.severity), title=f.title,
                           problem=f.problem, recommendation=f.recommendation, locations=[], source=f"llm:{skill}")
        if not locs and rids:
            r = next(x for x in reqs if x.id == rids[0])
            locs = [r.location.model_copy(update={"verified": False})]
        crit = f.criterion if f.criterion in C.ALL else ("set_consistent" if scope == "set" else "correct")
        return Finding(scope=scope, criterion=crit, severity=Severity(f.severity), title=f.title.strip(),
                       problem=f.problem.strip(), recommendation=f.recommendation.strip(), requirement_ids=rids,
                       locations=locs, source=f"llm:{skill}", confidence=f.confidence)

    def _ground_and_dedup(self, items: list[Finding]) -> list[Finding]:
        out: list[Finding] = []
        for f in items:
            if not f.locations:
                self.log("verify", f"Отброшено без привязки к тексту: «{f.title}»")
                continue
            dup = None
            for o in out:
                same_place = {(l.line_start) for l in o.locations} & {(l.line_start) for l in f.locations}
                same_primary = o.locations[0].line_start == f.locations[0].line_start
                if (same_primary and (_similar(o.title, f.title, 0.4)
                                      or (o.criterion == f.criterion and _similar(o.problem + o.title, f.problem + f.title, 0.5)))) \
                        or (same_place and _similar(o.title, f.title, 0.6)):
                    dup = o
                    break
            if dup:
                if dup.source == "rule" and f.source != "rule":
                    # формулировка модели богаче, а правило подтверждает дефект детерминированно
                    dup.title, dup.problem, dup.recommendation = f.title, f.problem, f.recommendation
                    dup.criterion, dup.source = f.criterion, f"{f.source}+rule"
                if SEV_ORDER[f.severity.value] < SEV_ORDER[dup.severity.value]:
                    dup.severity = f.severity
                for rid in f.requirement_ids:
                    if rid not in dup.requirement_ids:
                        dup.requirement_ids.append(rid)
                for l in f.locations:
                    if all(l.line_start != x.line_start for x in dup.locations):
                        dup.locations.append(l)
                continue
            out.append(f)
        for i, f in enumerate(out, start=1):
            f.id = f"C-{i:03d}"
        return out

    def _verify(self, doc: SourceDocument, cands: list[Finding]) -> list[Finding]:
        if not cands or self.llm is None:
            return cands
        skill = one(self.skills, "verify")
        decisions = {}
        for i in range(0, len(cands), 45):
            chunk = cands[i:i + 45]
            listing = json.dumps([{
                "id": f.id, "criterion": f.criterion, "severity": f.severity.value, "title": f.title,
                "problem": f.problem, "quotes": [l.quote for l in f.locations], "where": [l.ref for l in f.locations],
                "source": "правило" if f.source == "rule" else "LLM"} for f in chunk], ensure_ascii=False, indent=1)
            user = f"# Документ\n\n{doc.numbered()}\n\n# Замечания на проверку\n```json\n{listing}\n```\nВерни решение по КАЖДОМУ id."
            try:
                out = self.llm.structured(BASE_SYSTEM + "\n\n" + skill.render(), user, VerifyOut)
                decisions.update({d.id: d for d in out.decisions})
            except LLMError as e:
                self.log("verify", f"Верификатор недоступен для части замечаний ({e}); они оставлены без изменений")
        kept: list[Finding] = []
        rejected = 0
        by_id = {f.id: f for f in cands}
        for f in cands:
            d = decisions.get(f.id)
            if d is None:
                kept.append(f)
                continue
            if not d.keep:
                rejected += 1
                if d.duplicate_of and d.duplicate_of in by_id:
                    tgt = by_id[d.duplicate_of]
                    for rid in f.requirement_ids:
                        if rid not in tgt.requirement_ids:
                            tgt.requirement_ids.append(rid)
                continue
            f.severity = Severity(d.severity)
            kept.append(f)
        self._rejected = rejected
        self.log("verify", f"Подтверждено {len(kept)}, отклонено как ложные/дубли: {rejected}")
        return kept

    def _finalize(self, doc: SourceDocument, report: Report, kept: list[Finding], verified: bool):
        if not verified:
            kept = self._ground_and_dedup(getattr(self, "_raw", []))
        kept.sort(key=lambda f: (SEV_ORDER[f.severity.value], f.locations[0].line_start or 0 if f.locations else 0))
        for i, f in enumerate(kept, start=1):
            f.id = f"D-{i:02d}"
        report.findings = kept
        report.rejected_findings = getattr(self, "_rejected", 0)

        req_crit_keys = [c.key for c in C.REQUIREMENT_CRITERIA]
        reviews = []
        for r in report.requirements:
            checks = {c.criterion: c for c in getattr(self, "_req_checks", {}).get(r.id, []) if c.criterion in req_crit_keys}
            fs = [f for f in kept if r.id in f.requirement_ids]
            for f in fs:  # нарушение по критерию всегда отражается в статусе
                if f.criterion in req_crit_keys:
                    st = Status.fail if f.severity != Severity.minor else Status.warn
                    cur = checks.get(f.criterion)
                    if cur is None or STATUS_ORDER[st.value] < STATUS_ORDER[cur.status.value]:
                        checks[f.criterion] = CriterionCheck(criterion=f.criterion, status=st,
                                                             comment=(cur.comment if cur else "") or f.title)
            ordered = [checks.get(k) or CriterionCheck(criterion=k, status=Status.ok if self.llm else Status.na,
                                                        comment="" if self.llm else "не проверялось моделью")
                       for k in req_crit_keys]
            reviews.append(RequirementReview(requirement_id=r.id, checks=ordered, finding_ids=[f.id for f in fs]))
        report.reviews = reviews

        set_checks = []
        for c in C.SET_CRITERIA:
            got = getattr(self, "_set_checks", {}).get(c.key, [])
            fs = [f for f in kept if f.criterion == c.key]
            status = min((g.status for g in got), key=lambda s: STATUS_ORDER[s.value], default=Status.ok if self.llm else Status.na)
            if fs:
                worst = Status.fail if any(f.severity != Severity.minor for f in fs) else Status.warn
                if STATUS_ORDER[worst.value] < STATUS_ORDER[status.value]:
                    status = worst
            comment = " ".join(g.comment for g in got if g.comment) or ("" if self.llm else "не проверялось моделью")
            set_checks.append(SetCheck(criterion=c.key, status=status, comment=comment, finding_ids=[f.id for f in fs]))
        report.set_checks = set_checks
        if report.verdict is None:
            report.verdict = _fallback_verdict(report)

    def _verdict(self, report: Report) -> Verdict:
        skill = one(self.skills, "summary")
        listing = "\n".join(f"- {f.id} [{f.severity.ru}] {f.title} — {f.locations[0].ref if f.locations else ''}: {f.problem}"
                            for f in report.findings)
        try:
            out = self.llm.structured(BASE_SYSTEM + "\n\n" + skill.render(),
                                      f"Документ: {report.passport.document_name}\nТребований: {len(report.requirements)}\n"
                                      f"Подтверждённые дефекты:\n{listing}", VerdictOut)
        except LLMError:
            return _fallback_verdict(report)
        crit = len(report.critical)
        dev = out.ready_for_development and crit == 0
        test = out.ready_for_testing and crit == 0
        return Verdict(ready_for_development=dev, ready_for_testing=test, label=_label(dev, test),
                       rationale=out.rationale, fix_first=out.fix_first)


def _label(dev: bool, test: bool) -> str:
    if dev and test:
        return "Готов к разработке и тестированию"
    if dev or test:
        return "Готов частично — требуется доработка"
    return "Не готов к разработке и тестированию"


def _fallback_verdict(report: Report) -> Verdict:
    crit = report.critical
    ok = not crit and report.count("major") <= 2
    top = sorted(report.findings, key=lambda f: SEV_ORDER[f.severity.value])[:5]
    return Verdict(ready_for_development=ok, ready_for_testing=ok, label=_label(ok, ok),
                   rationale=(f"Найдено критичных дефектов: {len(crit)}, серьёзных: {report.count('major')}."
                              if report.findings else "Дефекты не обнаружены."),
                   fix_first=[f"{f.id}: {f.title} ({f.locations[0].ref if f.locations else ''}) — {f.recommendation}" for f in top])


STOP = {"через", "между", "также", "который", "которые", "требование", "требования", "документе", "документа",
        "отсутствует", "отсутствуют", "описание", "указано", "указан", "указаны"}


def _stems(s: str) -> set[str]:
    """Грубый стемминг: первые 5 букв значимых слов (русская морфология без словарей)."""
    return {w[:min(5, len(w) - 1)] for w in re.findall(r"\w{4,}", norm(s)) if w not in STOP}


def _similar(a: str, b: str, thr: float = 0.5) -> bool:
    wa, wb = _stems(a), _stems(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) >= thr
