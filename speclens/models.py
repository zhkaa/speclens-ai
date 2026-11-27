"""Доменная модель: одна структура данных, из которой строятся все форматы отчёта."""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field


class Severity(str, Enum):
    critical = "critical"
    major = "major"
    minor = "minor"

    @property
    def ru(self) -> str:
        return {"critical": "Критично", "major": "Серьёзно", "minor": "Незначительно"}[self.value]

    @property
    def rank(self) -> int:
        return {"critical": 0, "major": 1, "minor": 2}[self.value]


class Status(str, Enum):
    ok = "ok"
    warn = "warn"
    fail = "fail"
    na = "na"

    @property
    def ru(self) -> str:
        return {"ok": "Соответствует", "warn": "Есть замечания", "fail": "Нарушено", "na": "Не применимо"}[self.value]

    @property
    def mark(self) -> str:
        return {"ok": "✅", "warn": "⚠️", "fail": "❌", "na": "—"}[self.value]


class DiagLevel(str, Enum):
    info = "info"
    warning = "warning"
    error = "error"


class Diagnostic(BaseModel):
    level: DiagLevel
    code: str
    message: str


class Line(BaseModel):
    no: int
    text: str
    section: str = ""


class SourceDocument(BaseModel):
    """Документ после нормализации: плоский текст с номерами строк и путями разделов."""

    name: str
    path: str
    format: str
    sha256: str
    size_bytes: int
    lines: list[Line] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    extracted_by: str = ""

    @property
    def text(self) -> str:
        return "\n".join(l.text for l in self.lines)

    @property
    def readable(self) -> bool:
        return sum(len(l.text.strip()) for l in self.lines) >= 40

    def numbered(self) -> str:
        return "\n".join(f"{l.no:>4}| {l.text}" for l in self.lines)


class Location(BaseModel):
    section: str = ""
    line_start: int | None = None
    line_end: int | None = None
    quote: str = ""
    verified: bool = False

    @property
    def ref(self) -> str:
        if self.line_start is None:
            return self.section or "—"
        lines = f"стр. {self.line_start}" if self.line_end in (None, self.line_start) else f"стр. {self.line_start}–{self.line_end}"
        return f"{self.section}, {lines}" if self.section else lines


class Requirement(BaseModel):
    id: str  # идентификатор в отчёте: R-01
    doc_id: str | None = None  # идентификатор в документе: Ф-1 (если был)
    kind: str = "functional"
    summary: str
    location: Location


class CriterionCheck(BaseModel):
    criterion: str  # ключ критерия, см. speclens.criteria
    status: Status
    comment: str = ""


class Finding(BaseModel):
    id: str = ""
    scope: str = "requirement"  # requirement | set
    criterion: str
    severity: Severity
    title: str
    problem: str
    recommendation: str
    requirement_ids: list[str] = Field(default_factory=list)
    locations: list[Location] = Field(default_factory=list)
    source: str = "llm"  # llm | rule
    confidence: float = 0.8


class RequirementReview(BaseModel):
    requirement_id: str
    checks: list[CriterionCheck] = Field(default_factory=list)
    finding_ids: list[str] = Field(default_factory=list)


class SetCheck(BaseModel):
    criterion: str
    status: Status
    comment: str = ""
    finding_ids: list[str] = Field(default_factory=list)


class Passport(BaseModel):
    document_name: str
    document_path: str
    document_format: str
    document_sha256: str
    run_started: datetime
    run_finished: datetime | None = None
    duration_sec: float = 0
    provider: str
    model: str
    agent_version: str
    llm_calls: int = 0
    llm_cached: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    extracted_by: str = ""


class Verdict(BaseModel):
    ready_for_development: bool
    ready_for_testing: bool
    label: str
    rationale: str
    fix_first: list[str] = Field(default_factory=list)


class Report(BaseModel):
    passport: Passport
    status: str = "ok"  # ok | unreadable | failed
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    requirements: list[Requirement] = Field(default_factory=list)
    reviews: list[RequirementReview] = Field(default_factory=list)
    set_checks: list[SetCheck] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    verdict: Verdict | None = None
    rejected_findings: int = 0
    manual_review_minutes: int = 0
    source_lines: list[Line] = Field(default_factory=list)

    # --- удобные выборки для шаблонов ---
    def finding(self, fid: str) -> Finding | None:
        return next((f for f in self.findings if f.id == fid), None)

    def findings_for(self, rid: str) -> list[Finding]:
        return [f for f in self.findings if rid in f.requirement_ids]

    def review_for(self, rid: str) -> RequirementReview | None:
        return next((r for r in self.reviews if r.requirement_id == rid), None)

    @property
    def critical(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == Severity.critical]

    def count(self, sev: str) -> int:
        return sum(1 for f in self.findings if f.severity.value == sev)

    @property
    def requirements_with_issues(self) -> int:
        ids = {rid for f in self.findings for rid in f.requirement_ids}
        return sum(1 for r in self.requirements if r.id in ids)
