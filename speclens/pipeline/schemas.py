"""Схемы ответов модели (structured output). Модель отвечает строго по ним."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

SeverityL = Literal["critical", "major", "minor"]
StatusL = Literal["ok", "warn", "fail", "na"]


class SegItem(BaseModel):
    doc_id: str | None = Field(None, description="Идентификатор в документе (Ф-1 и т.п.) или null")
    kind: str = Field(description="functional|nonfunctional|data|integration|ui|api|acceptance|goal|architecture|process|testing|placeholder|other")
    summary: str = Field(description="Краткая формулировка, до 20 слов")
    quote: str = Field(description="Дословная подстрока из документа")
    line_start: int
    line_end: int


class SegmentOut(BaseModel):
    requirements: list[SegItem]


class RawFinding(BaseModel):
    criterion: str = Field(description="Ключ критерия из списка")
    severity: SeverityL
    title: str = Field(description="Короткий заголовок дефекта, до 10 слов")
    problem: str = Field(description="Что не так и к какому риску ведёт, со ссылкой на текст")
    recommendation: str = Field(description="Конкретная исправленная формулировка или вопрос заказчику")
    requirement_ids: list[str] = Field(default_factory=list, description="Идентификаторы R-xx")
    quotes: list[str] = Field(default_factory=list, description="Дословные фрагменты документа")
    confidence: float = Field(0.8, ge=0, le=1)


class CheckOut(BaseModel):
    criterion: str
    status: StatusL
    comment: str = ""


class ReqReviewOut(BaseModel):
    requirement_id: str
    checks: list[CheckOut]
    findings: list[RawFinding] = Field(default_factory=list)


class ReqBatchOut(BaseModel):
    reviews: list[ReqReviewOut]


class SetSkillOut(BaseModel):
    checks: list[CheckOut] = Field(default_factory=list)
    findings: list[RawFinding] = Field(default_factory=list)


class VerifyItem(BaseModel):
    id: str
    keep: bool
    severity: SeverityL
    duplicate_of: str | None = None
    reason: str = ""


class VerifyOut(BaseModel):
    decisions: list[VerifyItem]


class VerdictOut(BaseModel):
    ready_for_development: bool
    ready_for_testing: bool
    rationale: str
    fix_first: list[str]
