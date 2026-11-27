"""Конвейер целиком на офлайн-модели: нарезка, привязка цитат, верификация, все форматы отчёта."""

import json

from conftest import SAMPLE
from typer.testing import CliRunner

from speclens.pipeline import Pipeline
from speclens.pipeline.grounding import Grounder
from speclens.ingest import load_document
from speclens.report import FORMATS, render


def test_grounding_exact_and_fuzzy():
    g = Grounder(load_document(SAMPLE))
    loc = g.find("Месяц определяется по дате совершения покупки в Алматы")
    assert loc and loc.line_start == 38 and loc.verified
    loc2 = g.find("месяц  определяется по  дате совершения покупки в алматы")  # регистр и пробелы
    assert loc2 and loc2.line_start == 38
    assert g.find("Этой фразы в документе нет совсем и никогда не было") is None


def test_hybrid_segmentation_adds_missed_ids(settings, fake_llm):
    rep = Pipeline(settings, llm=fake_llm).run(str(SAMPLE))
    ids = {r.doc_id for r in rep.requirements}
    # модель вернула только Ф-2, детерминированный разбор добавил остальные
    assert {"Ф-1", "Ф-2", "Ф-3", "Ф-4"} <= ids
    assert any(r.kind == "acceptance" for r in rep.requirements)
    assert [r.id for r in rep.requirements][:2] == ["R-01", "R-02"]


def test_hallucinated_quotes_dropped_and_contradiction_kept(settings, fake_llm):
    rep = Pipeline(settings, llm=fake_llm).run(str(SAMPLE))
    titles = [f.title for f in rep.findings]
    assert "Галлюцинация" not in titles
    f = next(f for f in rep.findings if f.title == "Противоречие с критерием приёмки")
    assert {l.line_start for l in f.locations} == {38, 64}
    assert all(f.locations for f in rep.findings)  # каждое нарушение привязано к месту
    assert rep.verdict and not rep.verdict.ready_for_development
    assert rep.status == "ok"


def test_all_formats_render(settings, fake_llm):
    rep = Pipeline(settings, llm=fake_llm).run(str(SAMPLE))
    for fmt in FORMATS:
        if fmt == "pdf":
            continue  # требует браузер, проверяется отдельно
        data = render(rep, fmt)
        assert len(data) > 500, fmt
    md = render(rep, "md").decode("utf-8")
    for section in ("Паспорт прогона", "Как агент нарезал требования", "Проверка каждого требования",
                    "Проверка всего набора требований", "Сводка", "Итог"):
        assert section in md
    assert json.loads(render(rep, "json"))["passport"]["document_sha256"]


def test_without_llm_rules_still_work(settings):
    rep = Pipeline(settings).run(str(SAMPLE))
    assert rep.findings and any(d.code == "llm_unavailable" for d in rep.diagnostics)
    assert any(f.title == "Изменение данных через GET" for f in rep.findings)


def test_cli_unreadable_file_writes_diagnostic_report(tmp_path, monkeypatch):
    from speclens.cli import app

    monkeypatch.setenv("GEMINI_API_KEY", "")
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"%PDF-1.4 garbage")
    out = tmp_path / "out" / "report.md"
    res = CliRunner().invoke(app, ["check", str(bad), "-o", str(out), "-q"])
    assert res.exit_code == 2, res.output
    text = out.read_text("utf-8")
    assert "Документ не может быть проверен" in text and "Диагностика" in text
