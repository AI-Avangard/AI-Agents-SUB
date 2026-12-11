"""Извлечение текста из файлов. PDF/DOCX/XLSX используют опциональные библиотеки."""
from __future__ import annotations

from pathlib import Path

from ..errors import ExtractError

TEXT_SUFFIXES = {".txt", ".md", ".markdown"}
SUPPORTED_SUFFIXES = TEXT_SUFFIXES | {".pdf", ".docx", ".xlsx"}


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("cp1251")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def _cap(parts: list[str], max_chars: int) -> str:
    text = "\n".join(parts)
    if len(text) > max_chars:
        raise ExtractError("текст превышает лимит limits.max_text_mb")
    return text


def extract_text(path, max_bytes: int, max_chars: int) -> tuple[str, str]:
    """Возвращает (текст, заголовок). Бросает ExtractError."""
    p = Path(path)
    suf = p.suffix.lower()
    if suf not in SUPPORTED_SUFFIXES:
        raise ExtractError(f"неподдерживаемый формат {suf or '(без расширения)'}")
    try:
        size = p.stat().st_size
    except OSError as e:
        raise ExtractError(f"недоступен: {e}")
    if size > max_bytes:
        raise ExtractError(f"файл больше лимита ({size} байт)")
    if size == 0:
        return "", p.stem
    try:
        if suf in TEXT_SUFFIXES:
            return _decode(p.read_bytes()), p.stem
        if suf == ".pdf":
            return _pdf(p, max_chars), p.stem
        if suf == ".docx":
            return _docx(p, max_chars), p.stem
        return _xlsx(p, max_chars), p.stem
    except ExtractError:
        raise
    except ImportError as e:
        raise ExtractError(f"не установлена библиотека для {suf}: {e.name}")
    except Exception as e:  # повреждённые файлы дают самые разные исключения
        raise ExtractError(f"{suf}: файл повреждён или не читается ({type(e).__name__}: {str(e)[:120]})")


def _pdf(p: Path, max_chars: int) -> str:
    from pypdf import PdfReader
    reader = PdfReader(str(p), strict=False)
    if reader.is_encrypted:
        try:
            if not reader.decrypt(""):
                raise ExtractError("PDF зашифрован")
        except ExtractError:
            raise
        except Exception:
            raise ExtractError("PDF зашифрован")
    parts = []
    for page in reader.pages:
        parts.append(page.extract_text() or "")
        if sum(map(len, parts)) > max_chars:
            raise ExtractError("текст превышает лимит limits.max_text_mb")
    return _cap(parts, max_chars)


def _docx(p: Path, max_chars: int) -> str:
    from docx import Document
    doc = Document(str(p))
    parts = [para.text for para in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            parts.append(" | ".join(c.text.strip() for c in row.cells))
    return _cap(parts, max_chars)


def _xlsx(p: Path, max_chars: int) -> str:
    from openpyxl import load_workbook
    wb = load_workbook(str(p), read_only=True, data_only=True)
    parts: list[str] = []
    total = 0
    try:
        for ws in wb.worksheets:
            parts.append(f"## {ws.title}")
            for row in ws.iter_rows(values_only=True):
                line = " | ".join("" if v is None else str(v) for v in row).rstrip(" |")
                if line:
                    parts.append(line)
                    total += len(line)
                    if total > max_chars:
                        raise ExtractError("текст превышает лимит limits.max_text_mb")
    finally:
        wb.close()
    return "\n".join(parts)
