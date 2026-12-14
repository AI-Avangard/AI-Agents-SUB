"""Чтение данных ARCH (пользователи, проекты, права, файлы) в режиме только для чтения.

Agent Core никогда не пишет в базу ARCH. Права проверяются при каждом обращении
по тем же правилам, что и require_project() в app/main.py: доступ есть у
владельца проекта и у участников из project_members.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

TEXT_SUFFIXES = {".txt", ".md", ".markdown", ".csv", ".json", ".py", ".log", ".yaml", ".yml", ".xml",
                 ".html", ".htm", ".ini", ".cfg", ".toml", ".sql", ".ps1", ".js", ".ts", ".css"}
DOC_SUFFIXES = {".docx", ".pdf", ".xlsx"}


class ArchDataSource:
    def __init__(self, arch_db_path: Path | str, uploads_dir: Path | str) -> None:
        self.db_path = Path(arch_db_path).resolve()
        self.uploads_dir = Path(uploads_dir).resolve()

    def _connect(self) -> sqlite3.Connection:
        uri = self.db_path.as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=15)
        con.row_factory = sqlite3.Row
        return con

    def _one(self, sql: str, params: tuple) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute(sql, params).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def _all(self, sql: str, params: tuple) -> list[dict[str, Any]]:
        con = self._connect()
        try:
            return [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            con.close()

    # ------------------------------------------------------------------ права
    def user(self, user_id: int) -> dict[str, Any] | None:
        return self._one("SELECT id, username, display_name, role FROM users WHERE id=?", (int(user_id),))

    def is_admin(self, user_id: int) -> bool:
        user = self.user(user_id)
        return bool(user and user.get("role") == "admin")

    def project_role(self, user_id: int, project_id: int) -> str | None:
        """'owner', 'member' или None, если доступа к проекту нет."""
        row = self._one(
            "SELECT p.owner_id, m.role AS member_role FROM projects p "
            "LEFT JOIN project_members m ON m.project_id=p.id AND m.user_id=? WHERE p.id=?",
            (int(user_id), int(project_id)),
        )
        if not row:
            return None
        if row["owner_id"] == int(user_id):
            return "owner"
        if row["member_role"]:
            return "owner" if row["member_role"] == "owner" else "member"
        return None

    def user_project_ids(self, user_id: int) -> list[int]:
        rows = self._all(
            "SELECT DISTINCT p.id FROM projects p LEFT JOIN project_members m ON m.project_id=p.id "
            "WHERE p.owner_id=? OR m.user_id=?", (int(user_id), int(user_id)))
        return [r["id"] for r in rows]

    def project_names(self, project_ids: list[int]) -> dict[int, str]:
        if not project_ids:
            return {}
        marks = ",".join("?" for _ in project_ids)
        return {r["id"]: r["name"] for r in self._all(f"SELECT id, name FROM projects WHERE id IN ({marks})",
                                                       tuple(project_ids))}

    def user_names(self, user_ids: list[int]) -> dict[int, str]:
        if not user_ids:
            return {}
        marks = ",".join("?" for _ in user_ids)
        return {r["id"]: r["display_name"] for r in self._all(
            f"SELECT id, display_name FROM users WHERE id IN ({marks})", tuple(user_ids))}

    # ------------------------------------------------------------------ сведения о проекте
    def project_metadata(self, project_id: int) -> dict[str, Any] | None:
        project = self._one("SELECT p.id, p.name, p.description, p.created_at, u.display_name AS owner "
                            "FROM projects p JOIN users u ON u.id=p.owner_id WHERE p.id=?", (int(project_id),))
        if not project:
            return None
        members = self._all("SELECT u.display_name, m.role FROM project_members m JOIN users u ON u.id=m.user_id "
                            "WHERE m.project_id=? ORDER BY m.role, u.display_name", (int(project_id),))
        files = self.project_files(project_id)
        return {**project, "members": members,
                "files": [{k: f[k] for k in ("id", "name", "size", "uploaded_at")} for f in files]}

    def project_files(self, project_id: int) -> list[dict[str, Any]]:
        return self._all("SELECT id, original_name AS name, stored_name, size, uploaded_at FROM project_files "
                         "WHERE project_id=? ORDER BY uploaded_at DESC", (int(project_id),))

    def file_path(self, stored_name: str) -> Path:
        path = (self.uploads_dir / Path(stored_name).name).resolve()
        if self.uploads_dir not in path.parents:
            raise PermissionError("Файл вне хранилища ARCH")
        return path

    def read_file_text(self, file_row: dict[str, Any], max_chars: int) -> dict[str, Any]:
        """Извлекает текст документа. Возвращает {name, chars, text, truncated, error}."""
        name = file_row["name"]
        suffix = Path(name).suffix.lower()
        result: dict[str, Any] = {"name": name, "chars": 0, "text": "", "truncated": False, "error": None}
        try:
            path = self.file_path(file_row["stored_name"])
            if not path.is_file():
                result["error"] = "файл отсутствует в хранилище"
                return result
            if suffix in TEXT_SUFFIXES:
                raw = path.read_bytes()[: max_chars * 4 + 16]
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    text = raw.decode("cp1251", errors="replace")
            elif suffix == ".docx":
                text = _docx_text(path)
            elif suffix == ".pdf":
                text = _pdf_text(path, max_chars)
            elif suffix == ".xlsx":
                text = _xlsx_text(path, max_chars)
            else:
                result["error"] = f"формат {suffix or 'без расширения'} пока не поддерживается"
                return result
        except ImportError as exc:
            result["error"] = f"нет библиотеки для чтения: {exc.name}"
            return result
        except Exception as exc:  # noqa: BLE001 — повреждённый файл не должен ронять задачу
            result["error"] = f"не удалось прочитать: {type(exc).__name__}"
            return result
        text = text.replace("\x00", "")
        result["chars"] = len(text)
        if len(text) > max_chars:
            text = text[:max_chars]
            result["truncated"] = True
        result["text"] = text
        return result


def _docx_text(path: Path) -> str:
    import docx  # python-docx, уже есть в requirements ARCH

    document = docx.Document(str(path))
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _pdf_text(path: Path, max_chars: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    parts: list[str] = []
    total = 0
    for index, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""
        parts.append(f"[стр. {index}]\n{text}")
        total += len(text)
        if total > max_chars:
            break
    return "\n".join(parts)


def _xlsx_text(path: Path, max_chars: int) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(str(path), read_only=True, data_only=True)
    parts: list[str] = []
    total = 0
    try:
        for sheet in workbook.worksheets:
            parts.append(f"[лист {sheet.title}]")
            for row in sheet.iter_rows(values_only=True):
                cells = ["" if v is None else str(v) for v in row]
                if any(cells):
                    line = " | ".join(cells)
                    parts.append(line)
                    total += len(line)
                if total > max_chars:
                    return "\n".join(parts)
    finally:
        workbook.close()
    return "\n".join(parts)
