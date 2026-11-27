"""Рендереры отчёта. Все строятся из одной модели Report, поэтому содержимое во всех форматах одинаковое."""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .. import criteria as C
from ..models import Report, Severity
from .view import env as view_env, fmt_dt, fmt_duration, kind_ru, saved_time

TEMPLATES = Path(__file__).parent / "templates"
FORMATS = ("md", "html", "pdf", "docx", "docx-review", "xlsx", "json")
EXT = {"md": ".md", "html": ".html", "pdf": ".pdf", "docx": ".docx", "docx-review": ".review.docx",
       "xlsx": ".xlsx", "json": ".json", "zip": ".zip"}
MIME = {"md": "text/markdown; charset=utf-8", "html": "text/html; charset=utf-8", "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "docx-review": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "json": "application/json", "zip": "application/zip"}


def _cell(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).replace("|", "\\|").strip()


def _inline(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _jinja(autoescape: bool) -> Environment:
    e = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html"]) if autoescape else False,
                    trim_blocks=False, lstrip_blocks=False)
    e.filters["cell"] = _cell
    e.filters["inline"] = _inline
    return e


# ------------------------------------------------------------------ text formats
def to_markdown(r: Report) -> str:
    out = _jinja(False).get_template("report.md.j2").render(**view_env(r))
    return re.sub(r"\n{3,}", "\n\n", out).strip() + "\n"


def to_html(r: Report) -> str:
    return _jinja(True).get_template("report.html.j2").render(**view_env(r))


def to_json(r: Report) -> str:
    return r.model_dump_json(indent=2)


# ------------------------------------------------------------------ pdf
class PdfUnavailable(RuntimeError):
    pass


def to_pdf(r: Report) -> bytes:
    """HTML → PDF через Chromium (Playwright). Если Chromium не скачан — используется Edge/Chrome из системы."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise PdfUnavailable("Не установлен playwright: pip install playwright") from e
    html = to_html(r)
    errors = []
    with sync_playwright() as p:
        for kw in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
            try:
                browser = p.chromium.launch(**kw)
            except Exception as e:  # noqa: BLE001
                errors.append(str(e).splitlines()[0])
                continue
            try:
                page = browser.new_page()
                page.set_content(html, wait_until="load")
                return page.pdf(format="A4", print_background=True,
                                margin={"top": "16mm", "bottom": "16mm", "left": "14mm", "right": "14mm"},
                                display_header_footer=True, header_template="<span></span>",
                                footer_template='<div style="font-size:8px;color:#888;width:100%;text-align:center">'
                                                'SpecLens AI · стр. <span class="pageNumber"></span> из <span class="totalPages"></span></div>')
            finally:
                browser.close()
    raise PdfUnavailable("Не найден браузер для печати PDF. Выполните: python -m playwright install chromium. "
                         + "; ".join(errors[:1]))


# ------------------------------------------------------------------ docx
def _docx_base():
    from docx import Document
    from docx.shared import Pt

    d = Document()
    st = d.styles["Normal"]
    st.font.name = "Calibri"
    st.font.size = Pt(10.5)
    return d


def _shade(cell, hex_color: str):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color)
    tcPr.append(shd)


def _table(d, header: list[str], rows: list[list[str]], widths: list[float] | None = None):
    from docx.shared import Cm, Pt

    t = d.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    for i, h in enumerate(header):
        c = t.rows[0].cells[i]
        c.text = ""
        run = c.paragraphs[0].add_run(h)
        run.bold = True
        run.font.size = Pt(9.5)
        _shade(c, "F1EFE8")
    for row in rows:
        cells = t.add_row().cells
        for i, v in enumerate(row):
            cells[i].text = ""
            run = cells[i].paragraphs[0].add_run(str(v))
            run.font.size = Pt(9.5)
    if widths:
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = Cm(w)
    d.add_paragraph()
    return t


SEV_COLOR = {"critical": "A32D2D", "major": "854F0B", "minor": "5F5E5A"}


def _finding_docx(d, f):
    from docx.shared import Pt, RGBColor

    p = d.add_paragraph()
    r = p.add_run(f"{f.id} · {f.severity.ru} · {C.name(f.criterion)} — ")
    r.bold = True
    r.font.color.rgb = RGBColor.from_string(SEV_COLOR[f.severity.value])
    p.add_run(f.title).bold = True
    for l in f.locations:
        q = d.add_paragraph(style="List Bullet")
        q.add_run("Где: ").italic = True
        q.add_run(f"{l.ref} — «{_inline(l.quote)}»")
    for label, text in (("Проблема: ", f.problem), ("Рекомендация: ", f.recommendation)):
        q = d.add_paragraph(style="List Bullet")
        q.add_run(label).italic = True
        q.add_run(_inline(text))
    q = d.add_paragraph(style="List Bullet")
    run = q.add_run(f"Основание: {C.source(f.criterion)}" + (f"; требования: {', '.join(f.requirement_ids)}" if f.requirement_ids else ""))
    run.font.size = Pt(9)


def to_docx(r: Report) -> bytes:
    from docx.shared import Pt

    v = view_env(r)
    d = _docx_base()
    d.add_heading(f"Отчёт о проверке требований: «{r.passport.document_name}»", 0)
    d.add_paragraph("Сформирован агентом SpecLens AI автоматически. Проверка по ISO/IEC/IEEE 29148:2018 (п. 5.2.5, 5.2.6) "
                    "и IEEE Std 830-1998 (п. 4.3).").runs[0].font.size = Pt(9.5)
    if r.verdict:
        p = d.add_paragraph()
        p.add_run(f"Вердикт: {r.verdict.label}. ").bold = True
        p.add_run(f"Требований: {len(r.requirements)}, дефектов: {len(r.findings)} (критичных — {r.count('critical')}, "
                  f"серьёзных — {r.count('major')}, незначительных — {r.count('minor')}).")

    d.add_heading("1. Паспорт прогона", 1)
    pp = r.passport
    _table(d, ["Параметр", "Значение"], [
        ["Документ", pp.document_name], ["Путь", pp.document_path],
        ["Формат / способ чтения", f"{pp.document_format} / {pp.extracted_by}"], ["SHA-256", pp.document_sha256],
        ["Дата и время прогона", fmt_dt(pp.run_started)], ["Длительность", fmt_duration(pp.duration_sec)],
        ["Модель", f"{pp.provider} / {pp.model}"], ["Версия агента", pp.agent_version],
        ["Обращений к модели", f"{pp.llm_calls} (токенов: вход {pp.tokens_in}, выход {pp.tokens_out})"],
        ["Экономия времени", saved_time(r)]], [5, 12])
    if r.diagnostics:
        d.add_heading("Диагностика чтения документа", 2)
        _table(d, ["Уровень", "Код", "Сообщение"], [[x.level.value, x.code, x.message] for x in r.diagnostics], [2.5, 3.5, 11])

    if r.status == "unreadable":
        d.add_heading("Итог", 1)
        d.add_paragraph(f"{r.verdict.label}. {r.verdict.rationale}")
        for x in r.verdict.fix_first:
            d.add_paragraph(x, style="List Number")
        return _save(d)

    d.add_heading("2. Как агент нарезал требования", 1)
    _table(d, ["ID в отчёте", "ID в документе", "Тип", "Место", "Краткая формулировка / цитата"],
           [[q.id, q.doc_id or "—", kind_ru(q.kind), q.location.ref, f"{q.summary}\n«{_inline(q.location.quote)[:200]}»"]
            for q in r.requirements], [1.6, 1.8, 2.4, 4.2, 7])

    d.add_heading("3. Проверка каждого требования", 1)
    d.add_paragraph("Критерии ISO/IEC/IEEE 29148 §5.2.5. ✅ соответствует · ⚠️ есть замечания · ❌ нарушено · — не применимо.")
    for q in r.requirements:
        d.add_heading(f"{q.id}{f' ({q.doc_id})' if q.doc_id else ''} — {q.summary}", 2)
        p = d.add_paragraph()
        p.add_run(f"«{_inline(q.location.quote)}»").italic = True
        p.add_run(f"\n{q.location.ref}").font.size = Pt(9)
        rv = r.review_for(q.id)
        if rv:
            good = [c for c in rv.checks if c.status.value not in ("warn", "fail")]
            bad = [c for c in rv.checks if c.status.value in ("warn", "fail")]
            if good:
                d.add_paragraph(" · ".join(f"{c.status.mark} {C.name(c.criterion)}" for c in good)).runs[0].font.size = Pt(9)
            if bad:
                _table(d, ["Критерий", "Оценка", "Комментарий"],
                       [[C.name(c.criterion), f"{c.status.mark} {c.status.ru}", c.comment] for c in bad], [3.5, 3.2, 10.3])
        for f in v["detailed"][q.id]:
            _finding_docx(d, f)
        if v["referenced"][q.id]:
            d.add_paragraph("Также затрагивают: " + ", ".join(f"{f.id} ({f.title})" for f in v["referenced"][q.id]))
        if not v["detailed"][q.id] and not v["referenced"][q.id]:
            d.add_paragraph("Дефектов не обнаружено.")

    d.add_heading("4. Проверка всего набора требований", 1)
    _table(d, ["Критерий", "Основание", "Оценка", "Комментарий", "Дефекты"],
           [[C.name(s.criterion), C.source(s.criterion), f"{s.status.mark} {s.status.ru}", s.comment,
             ", ".join(s.finding_ids) or "—"] for s in r.set_checks], [3, 3, 2.6, 6.4, 2])
    d.add_heading("Дефекты уровня набора", 2)
    for f in v["set_findings"]:
        _finding_docx(d, f)

    d.add_heading("5. Сводка", 1)
    _table(d, ["Показатель", "Значение"], [
        ["Выделено требований", len(r.requirements)], ["Требований с дефектами", r.requirements_with_issues],
        ["Нарушений всего", len(r.findings)], ["Критичных", r.count("critical")], ["Серьёзных", r.count("major")],
        ["Незначительных", r.count("minor")], ["Отклонено верификатором", r.rejected_findings]], [8, 9])
    d.add_heading("Критичные дефекты", 2)
    for f in r.critical:
        d.add_paragraph(f"{f.id} {f.title} — {C.name(f.criterion)}; {f.locations[0].ref if f.locations else ''}", style="List Bullet")
    if not r.critical:
        d.add_paragraph("Критичных дефектов нет.")

    d.add_heading("6. Итог", 1)
    p = d.add_paragraph()
    p.add_run(r.verdict.label + ".").bold = True
    d.add_paragraph(f"Начинать разработку: {'да' if r.verdict.ready_for_development else 'нет'}", style="List Bullet")
    d.add_paragraph(f"Начинать тестирование: {'да' if r.verdict.ready_for_testing else 'нет'}", style="List Bullet")
    d.add_paragraph(r.verdict.rationale)
    d.add_paragraph().add_run("Что исправить в первую очередь:").bold = True
    for x in r.verdict.fix_first:
        d.add_paragraph(x, style="List Number")
    return _save(d)


def to_docx_review(r: Report) -> bytes:
    """Копия исходного документа с комментариями рецензента на цитатах — как правки от живого ревьюера."""
    from docx.shared import Pt

    d = _docx_base()
    d.add_heading(f"{r.passport.document_name} — замечания SpecLens AI", 0)
    d.add_paragraph(f"Текст документа с комментариями ревью ({len(r.findings)} замечаний). "
                    f"Вердикт: {r.verdict.label if r.verdict else '—'}.").runs[0].font.size = Pt(9.5)
    by_line: dict[int, list] = {}
    for f in r.findings:
        for l in f.locations[:1] or []:
            if l.line_start is not None:
                by_line.setdefault(l.line_start, []).append((f, l))
    for line in r.source_lines:
        t = line.text
        m = re.match(r"^(#{1,6})\s+(.*)", t)
        if m:
            para = d.add_heading(re.sub(r"[*`]", "", m.group(2)), min(len(m.group(1)), 4))
            runs = para.runs
        else:
            para = d.add_paragraph()
            runs = [para.add_run(re.sub(r"\*\*", "", t))] if t else []
        for f, loc in by_line.get(line.no, []):
            if not runs:
                runs = [para.add_run(" ")]
            text = (f"{f.id} · {f.severity.ru} · {C.name(f.criterion)}\n{f.title}\n\n{_inline(f.problem)}\n\n"
                    f"Рекомендация: {_inline(f.recommendation)}")
            try:
                d.add_comment(runs, text=text, author="SpecLens AI", initials="SL")
            except Exception:  # noqa: BLE001 — старый python-docx: вставляем примечание текстом
                n = d.add_paragraph()
                n.add_run(f"[{f.id}] {f.title}: {f.recommendation}").italic = True
    return _save(d)


def _save(d) -> bytes:
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ xlsx
def to_xlsx(r: Report) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.table import Table, TableStyleInfo

    wb = Workbook()
    ws = wb.active
    ws.title = "Дефекты"
    head = ["ID", "Серьёзность", "Критерий", "Основание", "Заголовок", "Где", "Цитата", "Проблема", "Рекомендация",
            "Требования", "Источник"]
    ws.append(head)
    fills = {"critical": "FCEBEB", "major": "FAEEDA", "minor": "F1EFE8"}
    for f in r.findings:
        l = f.locations[0] if f.locations else None
        ws.append([f.id, f.severity.ru, C.name(f.criterion), C.source(f.criterion), f.title, l.ref if l else "",
                   l.quote if l else "", f.problem, f.recommendation, ", ".join(f.requirement_ids),
                   "правило" if f.source == "rule" else f.source])
        ws.cell(ws.max_row, 2).fill = PatternFill("solid", fgColor=fills[f.severity.value])
    widths = [7, 13, 18, 22, 32, 30, 40, 60, 60, 14, 16]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    if r.findings:
        t = Table(displayName="Defects", ref=f"A1:{ws.cell(1, len(head)).column_letter}{ws.max_row}")
        t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        ws.add_table(t)
    ws.freeze_panes = "A2"

    ws2 = wb.create_sheet("Требования")
    ws2.append(["ID в отчёте", "ID в документе", "Тип", "Место", "Формулировка", "Цитата", "Дефекты"]
               + [c.name for c in C.REQUIREMENT_CRITERIA])
    for q in r.requirements:
        rv = r.review_for(q.id)
        marks = {c.criterion: c.status.mark for c in rv.checks} if rv else {}
        ws2.append([q.id, q.doc_id or "", kind_ru(q.kind), q.location.ref, q.summary, q.location.quote,
                    ", ".join(f.id for f in r.findings_for(q.id))] + [marks.get(c.key, "") for c in C.REQUIREMENT_CRITERIA])
    for i, w in enumerate([10, 10, 16, 34, 40, 50, 16] + [8] * 9, start=1):
        ws2.column_dimensions[ws2.cell(1, i).column_letter].width = w
    ws2.freeze_panes = "B2"

    ws3 = wb.create_sheet("Паспорт")
    pp = r.passport
    for k, v in [("Документ", pp.document_name), ("SHA-256", pp.document_sha256), ("Дата", fmt_dt(pp.run_started)),
                 ("Модель", f"{pp.provider} / {pp.model}"), ("Версия агента", pp.agent_version),
                 ("Длительность", fmt_duration(pp.duration_sec)), ("Вердикт", r.verdict.label if r.verdict else ""),
                 ("Требований", len(r.requirements)), ("Дефектов", len(r.findings)), ("Критичных", r.count("critical"))]:
        ws3.append([k, v])
    ws3.column_dimensions["A"].width = 18
    ws3.column_dimensions["B"].width = 80
    for ws_ in (ws, ws2):
        for c in ws_[1]:
            c.font = Font(bold=True)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ dispatch
RENDERERS = {
    "md": lambda r: to_markdown(r).encode("utf-8"),
    "html": lambda r: to_html(r).encode("utf-8"),
    "json": lambda r: to_json(r).encode("utf-8"),
    "pdf": to_pdf,
    "docx": to_docx,
    "docx-review": to_docx_review,
    "xlsx": to_xlsx,
}


def render(r: Report, fmt: str) -> bytes:
    if fmt == "zip":
        buf = io.BytesIO()
        stem = Path(r.passport.document_name).stem or "report"
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in FORMATS:
                try:
                    z.writestr(f"speclens-{stem}{EXT[f]}", RENDERERS[f](r))
                except PdfUnavailable:
                    continue
        return buf.getvalue()
    if fmt not in RENDERERS:
        raise ValueError(f"Неизвестный формат «{fmt}». Доступны: {', '.join(FORMATS)}, zip")
    return RENDERERS[fmt](r)


def export(r: Report, out: Path, formats: list[str]) -> list[tuple[str, Path | None, str | None]]:
    """Пишет отчёт в файлы. Возвращает [(формат, путь|None, ошибка|None)]."""
    out = Path(out)
    stem = out
    for e in sorted(EXT.values(), key=len, reverse=True):
        if str(out).lower().endswith(e):
            stem = Path(str(out)[: -len(e)])
            break
    stem.parent.mkdir(parents=True, exist_ok=True)
    results = []
    for f in formats:
        path = Path(str(stem) + EXT[f])
        try:
            path.write_bytes(render(r, f))
            results.append((f, path, None))
        except Exception as e:  # noqa: BLE001
            results.append((f, None, str(e)))
    return results


def format_from_path(p: str) -> str | None:
    low = p.lower()
    for f, e in sorted(EXT.items(), key=lambda x: len(x[1]), reverse=True):
        if low.endswith(e):
            return f
    return None
