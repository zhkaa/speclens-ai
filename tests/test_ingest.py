"""Устойчивость к любым входным файлам: агент не падает, а пишет диагностику."""

import io

import pytest

from speclens.ingest import load_document


def codes(doc):
    return {d.code for d in doc.diagnostics}


def errors(doc):
    return {d.code for d in doc.diagnostics if d.level.value == "error"}


def test_markdown_sample(tmp_path):
    from conftest import SAMPLE

    doc = load_document(SAMPLE)
    assert doc.readable and not errors(doc)
    assert doc.lines[37].text.startswith("* **Ф-2.**")  # номера строк совпадают с исходным файлом
    assert "Функциональные требования" in doc.lines[37].section


def test_missing_file(tmp_path):
    assert "not_found" in errors(load_document(tmp_path / "nope.pdf"))


def test_empty_file(tmp_path):
    p = tmp_path / "empty.docx"
    p.write_bytes(b"")
    assert "empty_file" in errors(load_document(p))


def test_corrupted_pdf(tmp_path):
    p = tmp_path / "broken.pdf"
    p.write_bytes(b"%PDF-1.7\n" + bytes(range(256)) * 20)
    doc = load_document(p)
    assert errors(doc), doc.diagnostics


def test_corrupted_docx(tmp_path):
    p = tmp_path / "broken.docx"
    p.write_bytes(b"PK\x03\x04" + b"\x00garbage" * 100)
    assert "corrupted" in errors(load_document(p))


def test_binary_garbage(tmp_path):
    p = tmp_path / "data.txt"
    p.write_bytes(bytes(range(256)) * 50)
    assert errors(load_document(p))


def test_legacy_doc(tmp_path):
    p = tmp_path / "old.doc"
    p.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600)
    assert "legacy_format" in errors(load_document(p))


def test_wrong_extension(tmp_path):
    p = tmp_path / "really_markdown.pdf"
    p.write_text("# ТЗ\n\n* **Ф-1.** Система должна отправлять уведомление в течение 60 секунд после события.", "utf-8")
    doc = load_document(p)
    assert "extension_mismatch" in codes(doc) and doc.readable


def test_cp1251_text(tmp_path):
    p = tmp_path / "win.txt"
    p.write_bytes("Ф-1. Система должна сохранять порог расходов клиента в тенге и показывать его.".encode("cp1251"))
    doc = load_document(p)
    assert doc.readable and "Система должна" in doc.text


def test_docx_with_table(tmp_path):
    import docx

    d = docx.Document()
    d.add_heading("Требования", 1)
    d.add_paragraph("Ф-1. Система должна хранить порог в тенге.")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Поле", "Значение"
    t.cell(1, 0).text, t.cell(1, 1).text = "Порог", "1000"
    p = tmp_path / "req.docx"
    d.save(p)
    doc = load_document(p)
    assert doc.format == "docx" and "| Порог | 1000 |" in doc.text and "## Требования" in doc.text


def test_xlsx(tmp_path):
    import openpyxl

    wb = openpyxl.Workbook()
    wb.active.append(["ID", "Требование"])
    wb.active.append(["Ф-1", "Система должна отправлять push в течение минуты"])
    p = tmp_path / "req.xlsx"
    wb.save(p)
    doc = load_document(p)
    assert "Ф-1" in doc.text


def test_pdf_with_text(tmp_path):
    import pymupdf

    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Requirement FR-1: the system shall send a push within 60 seconds.", fontsize=11)
    p = tmp_path / "req.pdf"
    pdf.save(p)
    doc = load_document(p)
    assert "FR-1" in doc.text and not errors(doc)


def test_scanned_pdf_without_llm(tmp_path):
    import pymupdf

    pdf = pymupdf.open()
    pdf.new_page()  # пустая страница = нет текстового слоя
    p = tmp_path / "scan.pdf"
    pdf.save(p)
    doc = load_document(p)
    assert "no_text_layer" in codes(doc) and "ocr_unavailable" in errors(doc)


def test_scanned_pdf_with_ocr(tmp_path):
    import pymupdf

    pdf = pymupdf.open()
    pdf.new_page()
    p = tmp_path / "scan.pdf"
    pdf.save(p)
    doc = load_document(p, ocr=lambda parts: "# Скан\n\n* **Ф-1.** Система должна отправлять push в течение 60 секунд.")
    assert doc.readable and doc.extracted_by == "llm-ocr"


def test_encrypted_pdf(tmp_path):
    import pymupdf

    pdf = pymupdf.open()
    pdf.new_page().insert_text((72, 72), "secret requirement text here for test")
    p = tmp_path / "enc.pdf"
    pdf.save(p, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="123", owner_pw="456")
    assert "encrypted" in errors(load_document(p))


def test_image_without_llm(tmp_path):
    p = tmp_path / "photo.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
    assert "ocr_unavailable" in errors(load_document(p))


def test_html(tmp_path):
    p = tmp_path / "r.html"
    p.write_text("<html><body><h2>ФТ</h2><ul><li>Ф-1. Система должна хранить порог.</li></ul>"
                 "<table><tr><td>a</td><td>b</td></tr></table></body></html>", "utf-8")
    doc = load_document(p)
    assert "## ФТ" in doc.text and "* Ф-1." in doc.text
