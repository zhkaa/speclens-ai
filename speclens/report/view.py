"""Представление отчёта: общие данные для всех рендереров (единый источник содержимого)."""

from __future__ import annotations

from .. import criteria as C
from ..models import Report

KIND_RU = {
    "functional": "Функциональное", "nonfunctional": "Нефункциональное", "data": "Данные",
    "integration": "Интеграция", "ui": "UI", "api": "API", "acceptance": "Критерий приёмки",
    "goal": "Цель", "architecture": "Архитектура", "process": "Процесс", "testing": "Тестирование",
    "placeholder": "Незаполненный раздел", "other": "Прочее",
}
STATUS_LABEL = {"unreadable": "Документ не прочитан", "partial": "Проверка выполнена частично", "ok": "Проверка выполнена"}


def kind_ru(k: str) -> str:
    return KIND_RU.get(k, k)


def fmt_dt(dt) -> str:
    if not dt:
        return "—"
    z = dt.strftime("%z")
    return dt.strftime("%d.%m.%Y %H:%M:%S") + (f" (UTC{z[:3]}:{z[3:]})" if z else "")


def fmt_duration(sec: float) -> str:
    m, s = divmod(int(round(sec)), 60)
    return f"{m} мин {s} с" if m else f"{s} с"


def saved_time(report: Report) -> str:
    if not report.manual_review_minutes:
        return "—"
    h, m = divmod(report.manual_review_minutes, 60)
    manual = f"{h} ч {m} мин" if h else f"{m} мин"
    p = report.passport
    if p.llm_calls and p.llm_cached == p.llm_calls:
        return f"≈ {manual} ручного ревью; прогон воспроизведён из кэша ответов модели за {fmt_duration(p.duration_sec)}"
    return f"≈ {manual} ручного ревью → {fmt_duration(p.duration_sec)} агентом"


def calls_text(p) -> str:
    cache = f", из кэша: {p.llm_cached}" if p.llm_cached else ""
    return f"{p.llm_calls}{cache} (токенов: вход {p.tokens_in}, выход {p.tokens_out})"


def home_of(f) -> str:
    """Где подробно описан дефект: у первого требования или в разделе набора."""
    if f.scope == "requirement" and f.requirement_ids:
        return f.requirement_ids[0]
    return "set"


def env(report: Report) -> dict:
    detailed = {rid: [f for f in report.findings if home_of(f) == rid] for rid in [r.id for r in report.requirements]}
    referenced = {r.id: [f for f in report.findings if r.id in f.requirement_ids and home_of(f) != r.id]
                  for r in report.requirements}
    set_findings = [f for f in report.findings if home_of(f) == "set"]
    return dict(
        detailed=detailed, referenced=referenced, set_findings=set_findings,
        r=report, C=C, cname=C.name, csource=C.source, kind_ru=kind_ru, fmt_dt=fmt_dt,
        fmt_duration=fmt_duration, saved=saved_time(report), calls=calls_text(report.passport), status_label=STATUS_LABEL.get(report.status, report.status),
        req_criteria=C.REQUIREMENT_CRITERIA, set_criteria=C.SET_CRITERIA,
    )
