from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

DOCUMENT_EXTENSIONS = {
    "pdf",
    "doc",
    "docx",
    "xls",
    "xlsx",
    "ppt",
    "pptx",
    "odt",
    "ods",
    "odp",
    "rtf",
}

DOCUMENT_MIMES = {
    "application/pdf",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation",
    "application/rtf",
    "text/rtf",
}


def is_document(path: Path, mime_type: str) -> bool:
    ext = path.suffix.lstrip(".").lower()
    return ext in DOCUMENT_EXTENSIONS or mime_type in DOCUMENT_MIMES


def extract_document_text(path: Path, max_chars: int) -> str | None:
    """Extract plain text from PDF / Office / OpenDocument files."""
    ext = path.suffix.lstrip(".").lower()
    try:
        if ext == "pdf":
            text = _extract_pdf(path)
        elif ext == "docx":
            text = _extract_docx(path)
        elif ext == "xlsx":
            text = _extract_xlsx(path)
        elif ext == "pptx":
            text = _extract_pptx(path)
        elif ext == "odt":
            text = _extract_odt(path)
        elif ext == "ods":
            text = _extract_ods(path)
        elif ext == "odp":
            text = _extract_odp(path)
        elif ext == "rtf":
            text = _extract_rtf(path)
        elif ext == "xls":
            text = _extract_xls(path)
        elif ext == "doc":
            text = _extract_doc_antiword(path)
        elif ext == "ppt":
            # Legacy PowerPoint still needs LibreOffice conversion.
            logger.info("legacy ppt not supported yet path=%s", path)
            return None
        else:
            return None
    except Exception as exc:
        logger.info("document extract failed path=%s err=%s", path, exc)
        return None

    if not text:
        return None
    text = " ".join(text.split())
    if len(text) > max_chars:
        text = text[:max_chars]
    return text


def _extract_xls(path: Path) -> str:
    import xlrd

    book = xlrd.open_workbook(str(path))
    parts: list[str] = []
    for sheet in book.sheets():
        parts.append(f"# Sheet: {sheet.name}")
        for row_idx in range(sheet.nrows):
            cells = []
            for col_idx in range(sheet.ncols):
                val = sheet.cell_value(row_idx, col_idx)
                if val is None or val == "":
                    continue
                cells.append(str(val).strip())
            if cells:
                parts.append("\t".join(cells))
    return "\n".join(parts)


def _extract_doc_antiword(path: Path) -> str:
    import subprocess

    try:
        result = subprocess.run(
            ["antiword", "-t", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("antiword is not installed in the indexer image") from exc
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "antiword failed").strip()
        raise RuntimeError(err[:500])
    return result.stdout or ""


def _extract_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    parts: list[str] = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(parts)


def _extract_docx(path: Path) -> str:
    from docx import Document

    doc = Document(str(path))
    parts = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_xlsx(path: Path) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    parts: list[str] = []
    for sheet in wb.worksheets:
        parts.append(f"# Sheet: {sheet.title}")
        for row in sheet.iter_rows(values_only=True):
            cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
            if cells:
                parts.append("\t".join(cells))
    wb.close()
    return "\n".join(parts)


def _extract_pptx(path: Path) -> str:
    from pptx import Presentation

    prs = Presentation(str(path))
    parts: list[str] = []
    for i, slide in enumerate(prs.slides, start=1):
        parts.append(f"# Slide {i}")
        for shape in slide.shapes:
            if hasattr(shape, "text") and shape.text and shape.text.strip():
                parts.append(shape.text.strip())
    return "\n".join(parts)


def _extract_odt(path: Path) -> str:
    from odf import teletype, text
    from odf.opendocument import load

    doc = load(str(path))
    parts = [teletype.extractText(el) for el in doc.getElementsByType(text.P)]
    parts += [teletype.extractText(el) for el in doc.getElementsByType(text.H)]
    return "\n".join(p for p in parts if p and p.strip())


def _extract_ods(path: Path) -> str:
    from odf.opendocument import load
    from odf.table import Table, TableCell, TableRow
    from odf import teletype

    doc = load(str(path))
    parts: list[str] = []
    for table in doc.getElementsByType(Table):
        name = table.getAttribute("name") or "Sheet"
        parts.append(f"# Sheet: {name}")
        for row in table.getElementsByType(TableRow):
            cells = []
            for cell in row.getElementsByType(TableCell):
                val = teletype.extractText(cell).strip()
                if val:
                    cells.append(val)
            if cells:
                parts.append("\t".join(cells))
    return "\n".join(parts)


def _extract_odp(path: Path) -> str:
    from odf import teletype, text
    from odf.opendocument import load
    from odf.draw import Page

    doc = load(str(path))
    parts: list[str] = []
    for i, page in enumerate(doc.getElementsByType(Page), start=1):
        parts.append(f"# Slide {i}")
        for el in page.getElementsByType(text.P):
            val = teletype.extractText(el).strip()
            if val:
                parts.append(val)
    return "\n".join(parts)


def _extract_rtf(path: Path) -> str:
    # Lightweight strip of RTF control words; good enough for summaries.
    raw = path.read_text(encoding="latin-1", errors="ignore")
    out: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\":
            i += 1
            if i < len(raw) and raw[i] in "{}\\":
                out.append(raw[i])
                i += 1
                continue
            while i < len(raw) and raw[i].isalpha():
                i += 1
            if i < len(raw) and raw[i] == "-":
                i += 1
            while i < len(raw) and raw[i].isdigit():
                i += 1
            if i < len(raw) and raw[i] == " ":
                i += 1
            continue
        if ch in "{}":
            i += 1
            continue
        if ch == "\r":
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)
