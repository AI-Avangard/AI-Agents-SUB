"""Доступ агентов разработки к коду проекта: чтение дерева и файлов, запуск тестов.

Правила безопасности:
  * папка кода задаётся только администратором (ARCH_AGENT_CODE_WORKSPACES), не моделью и не пользователем;
  * чтение не выходит за пределы папки (защита от ../ и ссылок наружу);
  * секреты, базы, бинарные и служебные каталоги не читаются и не попадают в промпт;
  * команда тестов берётся из настроек, модель её не выбирает и не меняет;
  * тесты запускаются без переменных окружения с токенами, паролями и ключами, с тайм-аутом.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", ".env", "node_modules", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".tox", ".idea", ".vscode", "dist", "build", ".next", "coverage",
    "htmlcov", "data", "backups", ".claude", "site-packages",
}
SECRET_NAME_RE = re.compile(
    r"(^\.env(\..*)?$|secret|password|passwd|credential|token|\.pem$|\.key$|\.pfx$|\.p12$|id_rsa|id_ed25519)",
    re.IGNORECASE,
)
# .env.example и подобные шаблоны настроек секретов не содержат и полезны агенту
SECRET_ALLOW_RE = re.compile(r"\.(example|sample|template)$", re.IGNORECASE)
TEXT_EXTENSIONS = {
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".html", ".htm", ".css",
    ".scss", ".json", ".toml", ".ini", ".cfg", ".yaml", ".yml", ".md", ".rst", ".txt", ".sql", ".sh", ".ps1",
    ".bat", ".cmd", ".cs", ".java", ".kt", ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".rb", ".php", ".xml",
    ".dockerfile", ".example",
}
TEXT_NAMES = {"dockerfile", "makefile", "requirements.txt", "pyproject.toml", "package.json", "readme"}
TEST_FILE_RE = re.compile(r"(^test_.*|.*_test\.[a-z]+$|.*\.(test|spec)\.[a-z]+$)", re.IGNORECASE)
SECRET_ENV_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE|CREDENTIAL|COOKIE|SESSION)", re.IGNORECASE)
MAX_TREE_FILES = 5000
MAX_FILE_BYTES = 1_000_000


class WorkspaceError(RuntimeError):
    retryable = False


def is_secret(name: str) -> bool:
    return bool(SECRET_NAME_RE.search(name)) and not SECRET_ALLOW_RE.search(name)


def is_text_file(path: Path) -> bool:
    name = path.name.lower()
    return path.suffix.lower() in TEXT_EXTENSIONS or name in TEXT_NAMES or name.startswith("readme")


def is_test_file(rel: str) -> bool:
    parts = rel.replace("\\", "/").split("/")
    return bool(TEST_FILE_RE.match(parts[-1])) or any(p in {"tests", "test", "__tests__", "spec"} for p in parts[:-1])


def safe_path(root: Path, rel: str) -> Path:
    """Путь внутри папки кода; выход наружу (../, абсолютный путь, ссылка) — ошибка."""
    root = root.resolve()
    candidate = (root / rel).resolve()
    if candidate != root and root not in candidate.parents:
        raise WorkspaceError(f"Путь вне папки кода: {rel}")
    return candidate


def scan_tree(root: Path) -> dict[str, Any]:
    """Дерево файлов без служебных каталогов и секретов: языки, тесты, размеры."""
    root = root.resolve()
    files: list[dict[str, Any]] = []
    skipped_secrets: list[str] = []
    truncated = False
    for current, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".") and not d.endswith(".egg-info"))
        base = Path(current)
        if base.is_symlink():
            dirs[:] = []
            continue
        for name in sorted(names):
            path = base / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                continue
            if is_secret(name):
                skipped_secrets.append(rel)
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            files.append({"path": rel, "size": size, "ext": path.suffix.lower() or name.lower(),
                          "text": is_text_file(path), "test": is_test_file(rel)})
            if len(files) >= MAX_TREE_FILES:
                truncated = True
                break
        if truncated:
            break
    by_ext: dict[str, int] = {}
    for item in files:
        by_ext[item["ext"]] = by_ext.get(item["ext"], 0) + 1
    tests = [f["path"] for f in files if f["test"] and f["text"]]
    return {
        "root_name": root.name,
        "files_total": len(files),
        "text_files": sum(1 for f in files if f["text"]),
        "test_files": tests[:200],
        "test_files_total": len(tests),
        "by_extension": dict(sorted(by_ext.items(), key=lambda kv: -kv[1])[:20]),
        "files": files,
        "skipped_secret_files": skipped_secrets[:50],
        "truncated": truncated,
    }


def normalize_scope(scope: str | None) -> str:
    """Область кода этапа: "" — весь проект, "." — только файлы в корне, "папка/." — только файлы самой папки
    (без подпапок), иначе путь к папке (со всеми подпапками) или файлу."""
    value = (scope or "").strip().replace("\\", "/").strip("/")
    while value.startswith("./"):
        value = value[2:]
    return value


def in_scope(path: str, scope: str) -> bool:
    if not scope:
        return True
    if scope == ".":
        return "/" not in path
    if scope.endswith("/."):
        base = scope[:-2]
        return path.startswith(base + "/") and "/" not in path[len(base) + 1:]
    return path == scope or path.startswith(scope + "/")


def scopes_overlap(paths: list[str], first: str, second: str) -> list[str]:
    """Файлы, попадающие в обе области (пусто — области не пересекаются)."""
    a, b = normalize_scope(first), normalize_scope(second)
    return [p for p in paths if in_scope(p, a) and in_scope(p, b)]


def scope_problem(root: Path, scope: str) -> str | None:
    """Ошибка области для проверки плана (None — область допустима)."""
    scope = normalize_scope(scope)
    if not scope or scope == ".":
        return None
    direct = scope.endswith("/.")
    base = scope[:-2] if direct else scope
    try:
        path = safe_path(root, base)
    except WorkspaceError as exc:
        return str(exc)
    if not path.exists():
        return f"Области кода «{scope}» нет в проекте"
    if direct and not path.is_dir():
        return f"«{scope}»: запись «папка/.» допустима только для папки"
    if any(part in SKIP_DIRS or is_secret(part) for part in base.split("/")):
        return f"Область «{scope}» закрыта для агентов (служебная папка или секреты)"
    return None


def folder_map(tree: dict[str, Any], budget: int, max_entries: int = 30) -> list[dict[str, Any]]:
    """Области кода для Planner: папки с объёмом текста; папки больше бюджета этапа делятся на подпапки."""
    files = [f for f in tree["files"] if f["text"] and f["size"] <= MAX_FILE_BYTES]

    def stats(scope: str) -> dict[str, Any]:
        inside = [f for f in files if in_scope(f["path"], scope)]
        return {"scope": scope, "files": len(inside), "chars": sum(f["size"] for f in inside),
                "tests": sum(1 for f in inside if f["test"])}

    def children(scope: str) -> list[str]:
        depth = 0 if scope == "." else scope.count("/") + 1
        names = set()
        for f in files:
            parts = f["path"].split("/")
            if len(parts) > depth + 1 and (scope == "." or f["path"].startswith(scope + "/")):
                names.add("/".join(parts[:depth + 1]))
        return sorted(names)

    result: list[dict[str, Any]] = []
    root_files = stats(".")
    if root_files["files"]:
        result.append(root_files)
    queue = children(".")
    while queue:
        scope = queue.pop(0)
        item = stats(scope)
        if not item["files"]:
            continue
        subs = children(scope)
        if item["chars"] > budget and subs and len(result) + len(queue) + len(subs) < max_entries:
            direct = [f for f in files if f["path"].startswith(scope + "/") and f["path"].count("/") == scope.count("/") + 1]
            if direct:
                result.append({"scope": f"{scope}/.", "files": len(direct), "chars": sum(f["size"] for f in direct),
                               "tests": sum(1 for f in direct if f["test"]), "note": "только файлы этой папки"})
            queue = subs + queue
            continue
        result.append(item)
    return result[:max_entries]


def _priority(item: dict[str, Any]) -> tuple[int, int, str]:
    """Сначала README и манифесты, затем исходники верхнего уровня, затем тесты; короткие пути раньше."""
    path = item["path"].lower()
    name = path.rsplit("/", 1)[-1]
    if name.startswith("readme") or name in {"requirements.txt", "pyproject.toml", "package.json"}:
        rank = 0
    elif item["test"]:
        rank = 2
    elif item["ext"] in {".md", ".txt", ".json", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".example"}:
        rank = 3
    else:
        rank = 1
    return rank, path.count("/"), path


def split_text(text: str, size: int) -> list[tuple[str, int]]:
    """Делит текст на фрагменты не длиннее size, по возможности по границе строки. Возвращает (фрагмент, № первой строки)."""
    size = max(1, size)
    pieces: list[tuple[str, int]] = []
    start, line = 0, 1
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            cut = text.rfind("\n", start, end)
            if cut > start + size // 2:
                end = cut + 1
        piece = text[start:end]
        pieces.append((piece, line))
        line += piece.count("\n")
        start = end
    return pieces or [("", 1)]


def _read_text(root: Path, item: dict[str, Any]) -> tuple[str, str]:
    try:
        return safe_path(root, item["path"]).read_text(encoding="utf-8", errors="replace"), ""
    except OSError as exc:
        return "", f"не прочитан: {exc.strerror or exc}"


def read_files(root: Path, tree: dict[str, Any], *, max_files: int, max_file_chars: int, max_total_chars: int,
               path_prefix: str = "", skip_files: int = 0, whole_files: bool = False,
               split_files: bool = False) -> dict[str, Any]:
    """Текст выбранных файлов кода в пределах лимитов. Возвращается в формате documents (как у документов проекта).

    Обход порциями: skip_files пропускает уже прочитанные единицы (в порядке приоритета), next_skip в ответе —
    откуда читать следующую порцию. whole_files=True не обрезает единицу под остаток бюджета, а переносит её
    в следующую порцию (если она не первая в порции). split_files=True делит длинный файл на фрагменты
    (не длиннее лимита на файл и на порцию) вместо обрезки; тогда единица — фрагмент файла.
    """
    prefix = normalize_scope(path_prefix)
    if prefix and prefix != ".":
        safe_path(root, prefix)
    candidates = [f for f in tree["files"] if f["text"] and f["size"] <= MAX_FILE_BYTES and in_scope(f["path"], prefix)]
    candidates.sort(key=_priority)
    # единица чтения: (файл, (текст фрагмента, № фрагмента, всего фрагментов, первая строка) | None)
    units: list[tuple[dict[str, Any], tuple[str, int, int, int] | None]] = []
    for item in candidates:
        if not split_files:
            units.append((item, None))
            continue
        text, error = _read_text(root, item)
        if error:
            units.append((dict(item, error=error), None))
            continue
        pieces = split_text(text, min(max_file_chars, max_total_chars))
        units += [(item, (piece, index, len(pieces), line)) for index, (piece, line) in enumerate(pieces, start=1)]
    skip_files = max(0, int(skip_files))
    pending = units[skip_files:]
    documents: list[dict[str, Any]] = []
    total = 0
    markers = {"TODO": 0, "FIXME": 0, "HACK": 0, "XXX": 0}
    consumed = 0
    for item, segment in pending:
        if len(documents) >= max_files or total >= max_total_chars:
            break
        if segment is None:
            text, error = ("", item["error"]) if item.get("error") else _read_text(root, item)
        else:
            text, error = segment[0], ""
        if error:
            consumed += 1
            documents.append({"name": item["path"], "path": item["path"], "text": "", "error": error})
            continue
        if whole_files and documents and min(len(text), max_file_chars) > max_total_chars - total:
            break
        consumed += 1
        for marker in markers:
            markers[marker] += len(re.findall(rf"\b{marker}\b", text))
        limit = min(max_file_chars, max_total_chars - total)
        truncated = len(text) > limit
        text = text[:limit]
        total += len(text)
        doc = {"name": item["path"], "path": item["path"], "text": text, "truncated": truncated,
               "lines": text.count("\n") + 1, "test": item["test"]}
        if segment is not None and segment[2] > 1:
            first = segment[3]
            doc["name"] = (f"{item['path']} [фрагмент {segment[1]}/{segment[2]}, строки "
                           f"{first}–{first + text.count(chr(10)) - (1 if text.endswith(chr(10)) else 0)}]")
            doc["segment"] = f"{segment[1]}/{segment[2]}"
        documents.append(doc)
    unread = {item["path"] for item, _ in units[skip_files + consumed:]}
    return {"documents": documents, "chars_total": total, "files_skipped": len(pending) - consumed,
            "markers": markers, "files_in_scope": len(candidates), "units_total": len(units),
            "files_unread": len(unread), "next_skip": skip_files + consumed}


# ---------------------------------------------------------------------- тесты
_UNITTEST_RAN = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.MULTILINE)
_UNITTEST_FAILED = re.compile(r"^FAILED \(([^)]*)\)", re.MULTILINE)
# Итоговая строка pytest: «===== 3 passed in 0.1s =====», а с -q — просто «77 passed in 17.84s»
_PYTEST_SUMMARY = re.compile(r"^(?:=+ )?((?:\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)"
                             r"|no tests ran)[^\n]*?) in [\d.]+s", re.IGNORECASE | re.MULTILINE)


def parse_test_output(output: str) -> dict[str, Any]:
    """Итоги unittest или pytest из вывода. Неизвестный формат — только код возврата."""
    counts = {"total": None, "passed": None, "failed": 0, "errors": 0, "skipped": 0}
    framework = "unknown"
    ran = _UNITTEST_RAN.findall(output)
    if ran:
        framework = "unittest"
        counts["total"] = int(ran[-1][0])
        failed = _UNITTEST_FAILED.findall(output)
        if failed:
            for part in failed[-1].split(","):
                key, _, value = part.strip().partition("=")
                if value.isdigit():
                    if key == "failures":
                        counts["failed"] = int(value)
                    elif key == "errors":
                        counts["errors"] = int(value)
                    elif key == "skipped":
                        counts["skipped"] = int(value)
        else:
            match = re.search(r"^OK \(skipped=(\d+)\)", output, re.MULTILINE)
            counts["skipped"] = int(match.group(1)) if match else 0
        counts["passed"] = counts["total"] - counts["failed"] - counts["errors"] - counts["skipped"]
    else:
        summary = _PYTEST_SUMMARY.findall(output)
        if summary:
            framework = "pytest"
            values = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
            for number, word in re.findall(r"(\d+) (passed|failed|errors?|skipped)", summary[-1]):
                key = "errors" if word.startswith("error") else word
                values[key] += int(number)
            counts.update(values)
            counts["total"] = sum(values.values())
    failing = sorted(set(re.findall(r"^(?:FAIL|ERROR): (\S+ \([^)]+\))", output, re.MULTILINE)
                         + re.findall(r"^(?:FAILED|ERROR) (\S+::\S+)", output, re.MULTILINE)))
    return {"framework": framework, **counts, "failing_tests": failing[:50]}


def build_command(command: str) -> list[str]:
    """Команда тестов из настроек. «python» заменяется интерпретатором, на котором работает ARCH (venv)."""
    parts = shlex.split(command, posix=os.name != "nt")
    parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] == '"' else p for p in parts]
    if not parts:
        raise WorkspaceError("Команда тестов не задана (ARCH_AGENT_TEST_COMMAND)")
    if parts[0].lower() in {"python", "python3", "python.exe", "py"}:
        parts[0] = sys.executable
    return parts


def clean_env() -> dict[str, str]:
    """Окружение без секретов ARCH (токены DEV TEAM, пароли, ключи)."""
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV_RE.search(k)}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_tests(root: Path, command: str, timeout: float, max_output_chars: int = 200_000) -> dict[str, Any]:
    argv = build_command(command)
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(argv, cwd=str(root), env=clean_env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
        output = proc.stdout.decode("utf-8", errors="replace")
        exit_code: int | None = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        output = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or "")
        exit_code = None
    except FileNotFoundError:
        raise WorkspaceError(f"Не найдена программа для запуска тестов: {argv[0]}") from None
    duration = round(time.monotonic() - started, 2)
    parsed = parse_test_output(output)
    if len(output) > max_output_chars:
        output = "…(начало вывода обрезано)…\n" + output[-max_output_chars:]
    return {"command": command, "exit_code": exit_code, "timed_out": timed_out, "duration_seconds": duration,
            "passed_run": exit_code == 0 and not timed_out, "output": output, **parsed}
