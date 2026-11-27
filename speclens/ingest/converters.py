"""Конвертеры форматов в markdown-подобный текст (заголовки, списки, таблицы сохраняются)."""

from __future__ import annotations

import re
import statistics
from io import BytesIO

from ..models import Diagnostic, DiagLevel


class ConversionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _cell(v) -> str:
    s = "" if v is None else str(v)
    return re.sub(r"\s+", " ", s).replace("|", "\\|").strip()


def md_table(rows: list[list]) -> str:
    rows = [[_cell(c) for c in r] for r in rows if any(_cell(c) for c in r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


# ---------------------------------------------------------------- text
def decode_text(data: bytes) -> tuple[str, str]:
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(enc, errors="replace"), enc
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    from charset_normalizer import from_bytes

    best = from_bytes(data).best()
    if best is not None:
        return str(best), best.encoding
    return data.decode("utf-8", errors="replace"), "utf-8 (с заменой символов)"


# ---------------------------------------------------------------- pdf
def pdf(data: bytes) -> tuple[str, str, list[Diagnostic]]:
    import pymupdf

    diags: list[Diagnostic] = []
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:  # noqa: BLE001
        raise ConversionError("corrupted", f"PDF повреждён и не открывается: {e}") from e
    if doc.needs_pass and not doc.authenticate(""):
        raise ConversionError("encrypted", "PDF защищён паролем. Снимите защиту и передайте документ повторно.")
    if doc.page_count == 0:
        raise ConversionError("no_pages", "В PDF нет ни одной страницы.")

    # базовый размер шрифта для распознавания заголовков
    sizes: list[float] = []
    for page in doc:
        for b in page.get_text("dict").get("blocks", []):
            for l in b.get("lines", []):
                for s in l.get("spans", []):
                    if s.get("text", "").strip():
                        sizes.append(round(s["size"], 1))
    body = statistics.median(sizes) if sizes else 10.0

    parts: list[str] = []
    broken_pages = 0
    for pno, page in enumerate(doc, start=1):
        try:
            tables = []
            try:
                tables = list(page.find_tables().tables)
            except Exception:  # noqa: BLE001
                tables = []
            tboxes = [pymupdf.Rect(t.bbox) for t in tables]
            items: list[tuple[float, str]] = []
            for t in tables:
                try:
                    items.append((t.bbox[1], md_table(t.extract())))
                except Exception:  # noqa: BLE001
                    pass
            for b in page.get_text("dict").get("blocks", []):
                if b.get("type") != 0:
                    continue
                if any(pymupdf.Rect(b["bbox"]).intersects(tb) for tb in tboxes):
                    continue
                for l in b.get("lines", []):
                    spans = [s for s in l.get("spans", []) if s.get("text", "").strip()]
                    if not spans:
                        continue
                    txt = "".join(s["text"] for s in l["spans"]).strip()
                    size = max(s["size"] for s in spans)
                    bold = all("bold" in s.get("font", "").lower() or (s.get("flags", 0) & 16) for s in spans)
                    if size >= body * 1.45 and len(txt) < 120:
                        txt = "# " + txt
                    elif size >= body * 1.2 and len(txt) < 120:
                        txt = "## " + txt
                    elif bold and size >= body * 1.05 and len(txt) < 100:
                        txt = "### " + txt
                    elif re.match(r"^[•●▪◦‣\-–]\s*", txt):
                        txt = "* " + re.sub(r"^[•●▪◦‣\-–]\s*", "", txt)
                    items.append((l["bbox"][1], txt))
            items.sort(key=lambda x: x[0])
            parts.append("\n".join(t for _, t in items))
        except Exception:  # noqa: BLE001
            broken_pages += 1
            parts.append(f"[страница {pno} не прочитана]")
    if broken_pages:
        diags.append(Diagnostic(level=DiagLevel.warning, code="broken_pages",
                                message=f"Не удалось прочитать страниц: {broken_pages} из {doc.page_count}."))
    return "\n\n".join(parts), f"PyMuPDF {pymupdf.__version__}", diags


def pdf_pages_as_images(data: bytes, max_pages: int = 20) -> list[tuple[bytes, str]]:
    import pymupdf

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for i, page in enumerate(doc):
        if i >= max_pages:
            break
        out.append((page.get_pixmap(dpi=150).tobytes("png"), "image/png"))
    return out


# ---------------------------------------------------------------- docx
def docx(data: bytes) -> str:
    import docx as _docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = _docx.Document(BytesIO(data))
    out: list[str] = []
    for el in d.element.body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(el, d)
            txt = p.text.strip()
            if not txt:
                out.append("")
                continue
            style = (p.style.name if p.style is not None else "") or ""
            m = re.search(r"(heading|заголовок)\s*(\d)", style, re.I)
            if style.lower() in ("title", "название"):
                out.append("# " + txt)
            elif m:
                out.append("#" * min(int(m.group(2)) + 1, 6) + " " + txt)
            elif "list" in style.lower() or "спис" in style.lower() or p._p.pPr is not None and p._p.pPr.numPr is not None:
                out.append("* " + txt)
            else:
                out.append(txt)
        elif tag == "tbl":
            t = Table(el, d)
            rows = []
            for r in t.rows:
                cells = []
                prev = None
                for c in r.cells:
                    cells.append("" if c._tc is prev else c.text)
                    prev = c._tc
                rows.append(cells)
            out += ["", md_table(rows), ""]
    return "\n".join(out)


# ---------------------------------------------------------------- xlsx
def xlsx(data: bytes) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(BytesIO(data), read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True)][:2000]
        out += [f"## Лист «{ws.title}»", "", md_table(rows), ""]
    return "\n".join(out)


# ---------------------------------------------------------------- pptx
def pptx(data: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(BytesIO(data))
    out = []
    for i, slide in enumerate(prs.slides, start=1):
        out.append(f"## Слайд {i}")
        for sh in slide.shapes:
            if sh.has_text_frame:
                for para in sh.text_frame.paragraphs:
                    t = "".join(r.text for r in para.runs).strip()
                    if t:
                        out.append(("* " if para.level else "") + t)
            if getattr(sh, "has_table", False) and sh.has_table:
                out += ["", md_table([[c.text for c in r.cells] for r in sh.table.rows]), ""]
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- html
def html(text: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(text, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    out: list[str] = []

    def walk(node):
        for ch in node.children:
            name = getattr(ch, "name", None)
            if name is None:
                s = str(ch).strip()
                if s:
                    out.append(s)
            elif re.fullmatch(r"h[1-6]", name):
                out.append("#" * int(name[1]) + " " + ch.get_text(" ", strip=True))
            elif name == "li":
                out.append("* " + ch.get_text(" ", strip=True))
            elif name == "table":
                rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])] for tr in ch.find_all("tr")]
                out.extend(["", md_table(rows), ""])
            elif name in ("p", "pre", "blockquote", "dt", "dd", "caption"):
                out.append(ch.get_text(" ", strip=True))
            else:
                walk(ch)

    walk(soup.body or soup)
    return "\n".join(out)


# ---------------------------------------------------------------- rtf
def rtf(text: str) -> str:
    text = re.sub(r"\\'([0-9a-f]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1251", "replace"), text)
    text = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) % 65536), text)
    text = re.sub(r"\\par[d]?", "\n", text)
    text = re.sub(r"\\[a-z]+-?\d* ?", "", text)
    text = re.sub(r"[{}]", "", text)
    return text
