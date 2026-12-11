"""Импорт: ChatGPT Export и локальные документы. SHA-256, дедупликация, версии, происхождение."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ..db import tx
from ..errors import ExtractError, ImportFailure, PathError
from ..events import log_event
from ..knowledge.lifecycle import supersede_document
from ..textnorm import clean_text
from ..util import jdump, now_iso, sha256_file, sha256_text
from . import safefs
from .chatgpt_export import CONV_RE, is_chatgpt_zip, iter_export_conversations, parse_conversation
from .extractors import SUPPORTED_SUFFIXES, extract_text

_MB = 1024 * 1024
_MAX_ERR_LIST = 200


def new_stats() -> dict:
    return {"files_seen": 0, "imported": 0, "new_versions": 0, "duplicates": 0,
            "skipped": 0, "empty": 0, "error_count": 0, "errors": []}


class Importer:
    def __init__(self, db, settings, job_id=None, allow_publish=None):
        self.db = db
        self.settings = settings
        self.job_id = job_id
        self.allow_publish = allow_publish
        self.inbox = Path(os.path.realpath(settings.path("inbox")))
        self.rejected = settings.path("rejected")
        self.limits = settings["limits"]

    # ---------- вспомогательное ----------
    def _rel(self, p: Path) -> str:
        try:
            return p.relative_to(self.inbox).as_posix()
        except ValueError:
            return p.name

    def _allow(self, kind: str) -> int:
        if self.allow_publish is not None:
            return int(bool(self.allow_publish))
        key = "chatgpt_allow_publish" if kind == "chatgpt_export" else "local_allow_publish"
        return int(bool(self.settings["rights"][key]))

    def _error(self, stats: dict, rel: str, msg: str) -> None:
        stats["error_count"] += 1
        if len(stats["errors"]) < _MAX_ERR_LIST:
            stats["errors"].append({"path": rel, "error": msg})
        log_event(self.db.conn(), self.job_id, "error", "import_error", {"path": rel, "error": msg})
        try:
            self.rejected.mkdir(parents=True, exist_ok=True)
            name = re.sub(r"[^\w.\-]+", "_", rel)[:80]
            ts = now_iso().replace(":", "").replace(".", "")
            (self.rejected / f"{name}.{ts}.reason.json").write_text(
                json.dumps({"path": rel, "error": msg, "at": now_iso()}, ensure_ascii=False),
                encoding="utf-8")
        except OSError:
            pass

    def _source_id(self, conn, kind, name, locator, sha) -> int:
        conn.execute(
            "INSERT OR IGNORE INTO sources(kind, name, locator, sha256, allow_publish, created_at) "
            "VALUES(?,?,?,?,?,?)", (kind, name, locator, sha, self._allow(kind), now_iso()))
        return conn.execute(
            "SELECT id FROM sources WHERE kind=? AND locator=? AND sha256=?",
            (kind, locator, sha)).fetchone()["id"]

    def _ingest(self, stats, kind, name, locator, sha, source_key, title, text, origin) -> None:
        conn = self.db.conn()
        text = clean_text(text)
        if not text:
            stats["empty"] += 1
            return
        csha = sha256_text(text)
        outcome = "new"
        with tx(conn):
            src_id = self._source_id(conn, kind, name, locator, sha)
            if conn.execute("SELECT 1 FROM documents WHERE content_sha256=? AND superseded=0",
                            (csha,)).fetchone():
                outcome = "duplicate"
            else:
                prior = conn.execute(
                    "SELECT id, version FROM documents WHERE source_key=? AND superseded=0 "
                    "ORDER BY version DESC LIMIT 1", (source_key,)).fetchone()
                version = 1
                if prior:
                    supersede_document(conn, prior["id"])
                    version = prior["version"] + 1
                    outcome = "new_version"
                conn.execute(
                    "INSERT INTO documents(source_id, source_key, title, content_sha256, version, "
                    "text, origin_json, status, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?, 'imported', ?, ?)",
                    (src_id, source_key, title, csha, version, text, jdump(origin),
                     now_iso(), now_iso()))
        key = {"new": "imported", "new_version": "new_versions", "duplicate": "duplicates"}[outcome]
        stats[key] += 1

    # ---------- сканирование ----------
    def _scan(self, base: Path, stats: dict):
        local, zips, chat_dirs = [], [], set()
        files = safefs.iter_files(base) if base.is_dir() else [base]
        for f in files:
            if CONV_RE.match(f.name):
                chat_dirs.add(f.parent)
        skip_dirs = {d for d in chat_dirs if d != self.inbox}
        for f in files:
            stats["files_seen"] += 1
            if any(d == f.parent or d in f.parents for d in skip_dirs):
                stats["skipped"] += 1
                continue
            if CONV_RE.match(f.name):
                stats["skipped"] += 1
                continue
            suf = f.suffix.lower()
            if suf == ".zip":
                try:
                    if is_chatgpt_zip(f):
                        zips.append(f)
                    else:
                        stats["skipped"] += 1
                except ImportFailure as e:
                    self._error(stats, self._rel(f), str(e))
            elif suf in SUPPORTED_SUFFIXES:
                local.append(f)
            else:
                stats["skipped"] += 1
        return local, zips, sorted(chat_dirs)

    # ---------- публичные операции ----------
    def import_inbox(self) -> dict:
        stats = new_stats()
        local, zips, dirs = self._scan(self.inbox, stats)
        for z in zips:
            self._import_chat(stats, z)
        for d in dirs:
            self._import_chat(stats, d)
        for f in local:
            self._import_file(stats, f)
        return stats

    def import_local(self, rel=None) -> dict:
        stats = new_stats()
        target = safefs.resolve_inside(self.inbox, rel)
        local, _zips, _dirs = self._scan(target, stats)
        for f in local:
            self._import_file(stats, f)
        return stats

    def import_chatgpt(self, rel) -> dict:
        stats = new_stats()
        target = safefs.resolve_inside(self.inbox, rel)
        if target.is_file():
            if target.suffix.lower() != ".zip":
                raise ImportFailure("ожидался ZIP или папка ChatGPT Export")
            stats["files_seen"] += 1
            self._import_chat(stats, target)
        else:
            dirs = sorted({f.parent for f in safefs.iter_files(target) if CONV_RE.match(f.name)})
            zips = []
            for f in safefs.iter_files(target):
                if f.suffix.lower() == ".zip":
                    try:
                        if is_chatgpt_zip(f):
                            zips.append(f)
                    except ImportFailure as e:
                        self._error(stats, self._rel(f), str(e))
            if not dirs and not zips and not stats["error_count"]:
                raise ImportFailure("ChatGPT Export не найден по указанному пути")
            for z in zips:
                self._import_chat(stats, z)
            for d in dirs:
                self._import_chat(stats, d)
        return stats

    # ---------- реализация ----------
    def _import_file(self, stats: dict, f: Path) -> None:
        rel = self._rel(f)
        try:
            sha = sha256_file(f)
            conn = self.db.conn()
            if conn.execute("SELECT 1 FROM sources WHERE kind='local_file' AND locator=? AND sha256=?",
                            (rel, sha)).fetchone():
                stats["duplicates"] += 1  # этот файл в этом виде уже импортирован целиком
                return
            text, title = extract_text(f, int(self.limits["max_file_mb"]) * _MB,
                                       int(self.limits["max_text_mb"]) * _MB)
            self._ingest(stats, "local_file", f.name, rel, sha, rel, title,
                         text, {"file": rel, "file_sha256": sha})
        except ExtractError as e:
            self._error(stats, rel, str(e))
        except OSError as e:
            self._error(stats, rel, f"ошибка чтения: {e}")

    def _import_chat(self, stats: dict, path: Path) -> None:
        rel = self._rel(path)
        try:
            sha = sha256_file(path) if path.is_file() else ""
            for conv in iter_export_conversations(path, self.limits):
                try:
                    d = parse_conversation(conv)
                    self._ingest(stats, "chatgpt_export", path.name, rel, sha, d["key"], d["title"],
                                 d["text"], {"export": rel, "conversation_id": d["id"],
                                             "create_time": d["create_time"],
                                             "update_time": d["update_time"]})
                except ImportFailure as e:
                    self._error(stats, f"{rel}#conversation", str(e))
        except ImportFailure as e:
            self._error(stats, rel, str(e))
        except OSError as e:
            self._error(stats, rel, f"ошибка чтения: {e}")
