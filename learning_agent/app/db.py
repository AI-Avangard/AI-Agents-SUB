"""SQLite: WAL, внешние ключи, транзакции, миграции, Backup API."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .util import now_iso


class Database:
    """Отдельное соединение на поток. Автокоммит выключен через isolation_level=None,
    транзакции открываются явно через tx()."""

    def __init__(self, path):
        self.path = str(path)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._all: list[sqlite3.Connection] = []

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                                check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=30000")
            self._local.c = c
            with self._lock:
                self._all.append(c)
        return c

    def close_all(self) -> None:
        with self._lock:
            for c in self._all:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            self._all.clear()
        self._local = threading.local()


@contextmanager
def tx(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE ... COMMIT / ROLLBACK. Вложенность не поддерживается."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def apply_migrations(conn: sqlite3.Connection, migrations_dir) -> list[str]:
    """Применяет *.sql по порядку имён, каждую атомарно. Идемпотентно."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    applied = []
    for f in sorted(Path(migrations_dir).glob("*.sql")):
        ver = f.stem
        if ver in done:
            continue
        sql = f.read_text(encoding="utf-8")
        ver_q = ver.replace("'", "''")
        script = (f"BEGIN IMMEDIATE;\n{sql}\n"
                  f"INSERT INTO schema_migrations(version, applied_at) "
                  f"VALUES('{ver_q}', '{now_iso()}');\nCOMMIT;")
        try:
            conn.executescript(script)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        applied.append(ver)
    return applied


def kv_get(conn, key: str, default=None):
    r = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def kv_set(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now_iso()))


def backup_sqlite(src: sqlite3.Connection, dest_path) -> None:
    """Согласованная копия через SQLite Backup API + проверка целостности."""
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(str(dest_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
    check_sqlite_file(dest_path)


def check_sqlite_file(path) -> None:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        res = c.execute("PRAGMA integrity_check").fetchall()
        if res != [("ok",)]:
            raise sqlite3.DatabaseError(f"integrity_check: {res[:3]}")
        fk = c.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            raise sqlite3.DatabaseError(f"foreign_key_check: {len(fk)} нарушений")
    finally:
        c.close()
