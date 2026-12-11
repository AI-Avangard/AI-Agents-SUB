"""Резервное копирование: SQLite через Backup API, снапшот Qdrant, версии моделей, манифест с SHA-256.
Восстановление SQLite: проверка манифеста, страховочная копия текущей БД, WAL/SHM переносятся, не удаляются."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from .db import backup_sqlite, check_sqlite_file
from .errors import AppError, ServiceUnavailable
from .util import now_iso, sha256_file


def create_backup(settings, db, store=None, llm=None, label: str = "backup") -> Path:
    base = settings.path("backups")
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = base / f"learning-agent-v0.1-{label}-{ts}"
    dest.mkdir(parents=True, exist_ok=False)
    manifest = {"created": now_iso(), "label": label, "components": {}, "warnings": [], "files": {}}

    # конфигурация приложения (без секретов)
    cfg_src = settings.root / "config"
    (dest / "project-config").mkdir()
    n = 0
    if cfg_src.is_dir():
        for f in cfg_src.iterdir():
            if f.is_file() and not f.name.lower().startswith("secrets"):
                shutil.copy2(f, dest / "project-config" / f.name)
                n += 1
    manifest["components"]["project-config"] = f"{n} файл(ов)"

    # SQLite
    (dest / "sqlite").mkdir()
    dbp = settings.path("db")
    if dbp.exists():
        backup_sqlite(db.conn(), dest / "sqlite" / "learning.db")
        manifest["components"]["sqlite"] = "ok (Backup API, integrity_check пройден)"
    else:
        manifest["components"]["sqlite"] = "БД ещё не существует"

    # Qdrant
    (dest / "qdrant").mkdir()
    if store is None:
        manifest["components"]["qdrant"] = "пропущено (клиент не передан)"
    else:
        try:
            snap = store.create_snapshot()
            if snap is None:
                manifest["components"]["qdrant"] = "коллекции ещё нет"
            else:
                name, data = snap
                (dest / "qdrant" / Path(name).name).write_bytes(data)
                manifest["components"]["qdrant"] = f"снапшот {name}"
        except (ServiceUnavailable, AppError) as e:
            manifest["components"]["qdrant"] = "ПРОПУЩЕНО"
            manifest["warnings"].append(f"Qdrant: {e}")

    # Ollama: только имена и digest, сами модели не копируются
    (dest / "ollama").mkdir()
    models = None
    if llm is not None:
        try:
            wanted = {settings["llm"]["model"], settings["llm"]["embedding_model"]}
            all_models = llm.models()
            models = [m for m in all_models
                      if m["name"] in wanted or any(m["name"].split(":")[0] == w.split(":")[0] for w in wanted)]
            if not models:
                manifest["warnings"].append("Ollama доступна, но нужные модели не найдены")
        except (ServiceUnavailable, AppError) as e:
            manifest["warnings"].append(f"Ollama: {e}")
    (dest / "ollama" / "models.json").write_text(
        json.dumps({"configured": {"model": settings["llm"]["model"], "embedding_model": settings["llm"]["embedding_model"],
                                   "embedding_dim": settings["llm"]["embedding_dim"]}, "installed": models},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    manifest["components"]["ollama"] = "digest моделей зафиксированы" if models else "digest не получены"

    for f in sorted(dest.rglob("*")):
        if f.is_file():
            manifest["files"][f.relative_to(dest).as_posix()] = {"sha256": sha256_file(f), "size": f.stat().st_size}
    (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    problems = verify_backup(dest)
    lines = [f"Резервная копия: {dest.name}", f"Создана: {manifest['created']}", ""]
    lines += [f"{k}: {v}" for k, v in manifest["components"].items()]
    lines += ["", "Предупреждения:"] + (manifest["warnings"] or ["нет"])
    lines += ["", "Проверка целостности:"] + (problems or ["OK"])
    (dest / "backup-report.txt").write_text("\n".join(lines), encoding="utf-8")
    if problems:
        raise AppError("Бэкап создан, но проверка не пройдена: " + "; ".join(problems))
    return dest


def verify_backup(dest) -> list[str]:
    dest = Path(dest)
    mf = dest / "manifest.json"
    if not mf.exists():
        return ["нет manifest.json"]
    try:
        manifest = json.loads(mf.read_text(encoding="utf-8"))
    except ValueError:
        return ["manifest.json повреждён"]
    problems = []
    for rel, meta in manifest.get("files", {}).items():
        f = dest / rel
        if not f.is_file():
            problems.append(f"нет файла {rel}")
        elif sha256_file(f) != meta["sha256"]:
            problems.append(f"хеш не совпадает: {rel}")
    dbf = dest / "sqlite" / "learning.db"
    if dbf.exists():
        try:
            check_sqlite_file(dbf)
        except sqlite3.DatabaseError as e:
            problems.append(f"SQLite: {e}")
    return problems


def restore_sqlite(settings, backup_dir) -> Path:
    """Только собственная БД Learning Agent. Приложение должно быть остановлено (проверяет вызывающий)."""
    backup_dir = Path(backup_dir)
    problems = verify_backup(backup_dir)
    if problems:
        raise AppError("Бэкап не прошёл проверку: " + "; ".join(problems))
    src = backup_dir / "sqlite" / "learning.db"
    if not src.exists():
        raise AppError("в бэкапе нет sqlite/learning.db")
    target = settings.path("db")
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    if target.exists():
        # страховочная копия текущего состояния (учитывает WAL)
        c = sqlite3.connect(str(target), timeout=5)
        try:
            c.execute("BEGIN IMMEDIATE")  # убеждаемся, что БД никто не пишет
            c.execute("ROLLBACK")
            safety = target.with_name(f"{target.stem}.before-restore-{ts}.db")
            d = sqlite3.connect(str(safety))
            try:
                c.backup(d)
            finally:
                d.close()
        except sqlite3.OperationalError as e:
            raise AppError(f"БД занята, остановите приложение: {e}")
        finally:
            c.close()
        for suf in ("-wal", "-shm"):  # переносим, не удаляем
            side = Path(str(target) + suf)
            if side.exists():
                os.replace(side, Path(str(side) + f".before-restore-{ts}"))
    tmp = target.with_name(target.name + f".restore-tmp-{ts}")
    shutil.copy2(src, tmp)
    check_sqlite_file(tmp)
    os.replace(tmp, target)
    check_sqlite_file(target)
    return target
