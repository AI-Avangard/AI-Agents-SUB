"""Защита рабочей папки: запрет выхода за пределы, symlink и reparse points."""
from __future__ import annotations

import os
from pathlib import Path

from ..errors import PathError

_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
_SKIP_NAMES = {".gitkeep", "thumbs.db", "desktop.ini", ".ds_store"}


def is_reparse_point(p) -> bool:
    try:
        p = Path(p)
        if p.is_symlink():
            return True
        attrs = getattr(os.lstat(p), "st_file_attributes", 0)
        return bool(attrs & _REPARSE)
    except OSError:
        return True


def resolve_inside(base, user_path) -> Path:
    """Возвращает путь внутри base или бросает PathError. Пустой путь = сам base."""
    base_r = Path(os.path.realpath(base))
    if user_path is None or str(user_path).strip() in ("", "."):
        return base_r
    s = str(user_path)
    if "\x00" in s:
        raise PathError("недопустимый символ в пути")
    raw = Path(s)
    cand = Path(os.path.normpath(raw if raw.is_absolute() else base_r / raw))
    try:
        rel = cand.relative_to(base_r)
    except ValueError:
        raise PathError("путь вне рабочей папки обмена")
    cur = base_r
    for part in rel.parts:
        if ":" in part:
            raise PathError("недопустимый символ в имени")
        cur = cur / part
        if not os.path.lexists(cur):
            raise PathError(f"не найден: {rel.as_posix()}")
        if is_reparse_point(cur):
            raise PathError("symlink/reparse point запрещены")
    return cur


def iter_files(base):
    """Все обычные файлы под base в детерминированном порядке; symlink/reparse пропускаются."""
    base = Path(base)
    if is_reparse_point(base):
        raise PathError("symlink/reparse point запрещены")
    found: list[Path] = []
    stack = [base]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            continue
        for e in entries:
            name = e.name
            if name.startswith(("~$", ".")) or name.lower() in _SKIP_NAMES:
                continue
            p = Path(e.path)
            if is_reparse_point(p):
                continue
            if e.is_dir(follow_symlinks=False):
                stack.append(p)
            elif e.is_file(follow_symlinks=False):
                found.append(p)
    found.sort(key=lambda x: str(x))
    return found
