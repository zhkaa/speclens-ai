"""Чтение документа любого формата в нормализованный текст с номерами строк.

Принцип: агент никогда не падает на входном файле. Любая проблема (пустой файл,
повреждённый архив, PDF без текстового слоя, пароль, неверное расширение)
превращается в Diagnostic, который попадает в отчёт.
"""

from __future__ import annotations

import hashlib
import re
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Callable

from ..models import Diagnostic, DiagLevel, Line, SourceDocument
from . import converters

# OCR-функция: принимает список (байты изображения/PDF, mime) и возвращает markdown-текст.
OcrFn = Callable[[list[tuple[bytes, str]]], str]

MAX_BYTES = 30 * 1024 * 1024
IMAGE_MAGIC = {
    b"\x89PNG": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"GIF8": "image/gif",
    b"BM": "image/bmp",
    b"II*\x00": "image/tiff",
    b"MM\x00*": "image/tiff",
}
EXT_FORMAT = {
    ".md": "markdown", ".markdown": "markdown", ".txt": "text", ".pdf": "pdf",
    ".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx", ".html": "html", ".htm": "html",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image", ".bmp": "image",
    ".tif": "image", ".tiff": "image", ".webp": "image", ".rtf": "rtf", ".csv": "text",
    ".json": "text", ".xml": "text", ".yaml": "text", ".yml": "text", ".doc": "doc", ".xls": "xls",
}


def _diag(level: str, code: str, msg: str) -> Diagnostic:
    return Diagnostic(level=DiagLevel(level), code=code, message=msg)


def sniff(data: bytes, ext: str) -> str:
    """Определяет формат по содержимому, а не по расширению."""
    head = data[:16]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        try:
            names = zipfile.ZipFile(BytesIO(data)).namelist()
        except zipfile.BadZipFile:
            return "broken_zip"
        if any(n.startswith("word/") for n in names):
            return "docx"
        if any(n.startswith("xl/") for n in names):
            return "xlsx"
        if any(n.startswith("ppt/") for n in names):
            return "pptx"
        return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "ole"  # старые .doc/.xls
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image"
    for magic in IMAGE_MAGIC:
        if head.startswith(magic):
            return "image"
    # текст?
    sample = data[:4096]
    if b"\x00" in sample and not (sample.startswith(b"\xff\xfe") or sample.startswith(b"\xfe\xff")):
        return "binary"
    probe = sample.decode("utf-8", errors="ignore").lstrip().lower()
    if probe.startswith("<!doctype html") or probe.startswith("<html") or ext in (".html", ".htm"):
        return "html"
    if ext in (".md", ".markdown"):
        return "markdown"
    return "text"


def image_mime(data: bytes) -> str:
    if data[:4] == b"RIFF":
        return "image/webp"
    for magic, mime in IMAGE_MAGIC.items():
        if data.startswith(magic):
            return mime
    return "image/png"


def to_lines(text: str) -> list[Line]:
    """Разбивает markdown-текст на строки и вычисляет путь раздела по заголовкам."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    stack: list[tuple[int, str]] = []
    out: list[Line] = []
    in_code = False
    for i, raw in enumerate(text.split("\n"), start=1):
        s = raw.rstrip()
        if s.strip().startswith("```"):
            in_code = not in_code
        m = None if in_code else re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", s)
        if m:
            level = len(m.group(1))
            title = re.sub(r"[*_`]", "", m.group(2)).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
        section = " › ".join(t for lvl, t in stack if lvl > 1 or len(stack) == 1)
        out.append(Line(no=i, text=s, section=section))
    return out


def load_document(path: str | Path, ocr: OcrFn | None = None) -> SourceDocument:
    p = Path(path)
    ext = p.suffix.lower()
    base = dict(name=p.name, path=str(p), format=EXT_FORMAT.get(ext, ext.lstrip(".") or "unknown"),
                sha256="", size_bytes=0)

    if not p.exists():
        return SourceDocument(**base, diagnostics=[_diag("error", "not_found", f"Файл не найден: {p}")])
    if p.is_dir():
        return SourceDocument(**base, diagnostics=[_diag("error", "is_directory", f"Указан каталог, а не файл: {p}")])
    try:
        data = p.read_bytes()
    except OSError as e:
        return SourceDocument(**base, diagnostics=[_diag("error", "read_error", f"Не удалось прочитать файл: {e}")])

    base["sha256"] = hashlib.sha256(data).hexdigest()
    base["size_bytes"] = len(data)
    diags: list[Diagnostic] = []

    if not data.strip():
        return SourceDocument(**base, diagnostics=[_diag("error", "empty_file", "Файл пустой (0 байт или только пробелы).")])
    if len(data) > MAX_BYTES:
        return SourceDocument(**base, diagnostics=[_diag(
            "error", "too_large", f"Файл слишком большой: {len(data) // 1024 // 1024} МБ (лимит {MAX_BYTES // 1024 // 1024} МБ).")])

    fmt = sniff(data, ext)
    expected = EXT_FORMAT.get(ext)
    textish = ("text", "markdown", "html")
    if expected and fmt != expected and not (expected in textish and fmt in textish) \
            and not (expected in ("doc", "xls") and fmt == "ole") and fmt not in ("broken_zip", "binary"):
        diags.append(_diag("warning", "extension_mismatch",
                           f"Расширение «{ext}» не совпадает с содержимым (определено как {fmt}). Файл прочитан по содержимому."))
    base["format"] = fmt

    text = ""
    extracted_by = ""
    try:
        if fmt == "pdf":
            text, extracted_by, d = converters.pdf(data)
            diags += d
            if not _has_text(text) and not any(x.level == DiagLevel.error for x in d):
                diags.append(_diag("warning", "no_text_layer",
                                   "В PDF нет текстового слоя (скан или изображение). Запущено распознавание через мультимодальную модель."))
                text, extracted_by, d2 = _run_ocr(ocr, converters.pdf_pages_as_images(data))
                diags += d2
        elif fmt == "docx":
            text, extracted_by = converters.docx(data), "python-docx"
        elif fmt == "xlsx":
            text, extracted_by = converters.xlsx(data), "openpyxl"
        elif fmt == "pptx":
            text, extracted_by = converters.pptx(data), "python-pptx"
        elif fmt == "html":
            text, extracted_by = converters.html(converters.decode_text(data)[0]), "beautifulsoup4"
        elif fmt == "rtf":
            text, extracted_by = converters.rtf(converters.decode_text(data)[0]), "rtf-strip"
        elif fmt in ("text", "markdown"):
            text, enc = converters.decode_text(data)
            extracted_by = f"text ({enc})"
            if enc not in ("utf-8", "ascii", "utf_8"):
                diags.append(_diag("info", "encoding", f"Кодировка определена как {enc}."))
            if "�" in text:
                diags.append(_diag("warning", "bad_chars", "В тексте есть нераспознанные символы — возможно, файл частично повреждён."))
        elif fmt == "image":
            diags.append(_diag("info", "image_input", "На вход подано изображение. Текст распознан мультимодальной моделью."))
            text, extracted_by, d2 = _run_ocr(ocr, [(data, image_mime(data))])
            diags += d2
        elif fmt == "broken_zip":
            diags.append(_diag("error", "corrupted",
                               "Файл повреждён: заголовок похож на DOCX/XLSX/PPTX (ZIP), но архив не открывается. Пересохраните документ."))
        elif fmt == "ole":
            diags.append(_diag("error", "legacy_format",
                               "Старый двоичный формат Office (.doc/.xls) не поддерживается. Сохраните документ как DOCX, PDF или XLSX."))
        elif fmt == "zip":
            diags.append(_diag("error", "unsupported_archive", "Это ZIP-архив, а не документ. Распакуйте его и передайте файл с требованиями."))
        else:
            diags.append(_diag("error", "binary_unknown",
                               "Файл двоичный и не распознан ни как один из поддерживаемых форматов (PDF, DOCX, XLSX, PPTX, HTML, MD, TXT, RTF, изображения)."))
    except converters.ConversionError as e:
        diags.append(_diag("error", e.code, e.message))
    except Exception as e:  # noqa: BLE001 — любой сбой парсера превращаем в диагностику
        diags.append(_diag("error", "corrupted", f"Не удалось разобрать файл формата {fmt}: {type(e).__name__}: {e}. Вероятно, файл повреждён."))

    doc = SourceDocument(**base, lines=to_lines(text) if text else [], diagnostics=diags, extracted_by=extracted_by)
    if not any(x.level == DiagLevel.error for x in diags) and not doc.readable:
        doc.diagnostics.append(_diag("error", "no_text", "Из документа не удалось извлечь осмысленный текст (менее 40 символов)."))
    return doc


def _has_text(text: str) -> bool:
    return len(re.sub(r"\s+", "", text)) >= 40


def _run_ocr(ocr: OcrFn | None, parts: list[tuple[bytes, str]]) -> tuple[str, str, list[Diagnostic]]:
    if not parts:
        return "", "", [_diag("error", "no_pages", "В документе нет страниц для распознавания.")]
    if ocr is None:
        return "", "", [_diag("error", "ocr_unavailable", "Распознавание текста недоступно: не настроена мультимодальная модель (ключ API).")]
    try:
        return ocr(parts), "llm-ocr", []
    except Exception as e:  # noqa: BLE001
        return "", "", [_diag("error", "ocr_failed", f"Распознавание текста моделью не удалось: {type(e).__name__}: {e}")]
