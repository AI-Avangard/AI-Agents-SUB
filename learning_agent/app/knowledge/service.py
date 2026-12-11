"""Выдача знаний с происхождением, публикация, отклонение."""
from __future__ import annotations

from ..db import tx
from ..errors import NotFound, StateError
from ..util import jdump, jload, now_iso

_SELECT = """
SELECT ki.id, ki.claim, ki.quote, ki.topic_key, ki.status, ki.created_at, ki.updated_at,
       d.id AS document_id, d.title AS document_title, d.version AS document_version,
       d.content_sha256 AS document_sha256, d.source_key, d.origin_json, d.superseded,
       s.id AS source_id, s.kind AS source_kind, s.name AS source_name,
       s.locator AS source_locator, s.sha256 AS source_sha256,
       c.id AS chunk_id, c.idx AS chunk_idx,
       (SELECT published_at FROM publications p WHERE p.knowledge_item_id = ki.id
         AND p.withdrawn_at IS NULL ORDER BY p.id DESC LIMIT 1) AS published_at
FROM knowledge_items ki
JOIN documents d ON d.id = ki.document_id
JOIN sources s ON s.id = d.source_id
JOIN chunks c ON c.id = ki.chunk_id
"""


def _row(r) -> dict:
    d = dict(r)
    d["origin"] = jload(d.pop("origin_json"), {})
    d["document_superseded"] = bool(d.pop("superseded"))
    return d


def list_items(conn, statuses: list[str], limit: int = 50, offset: int = 0) -> dict:
    ph = ",".join("?" * len(statuses))
    total = conn.execute(f"SELECT COUNT(*) FROM knowledge_items WHERE status IN ({ph})",
                         statuses).fetchone()[0]
    rows = conn.execute(f"{_SELECT} WHERE ki.status IN ({ph}) ORDER BY ki.id LIMIT ? OFFSET ?",
                        [*statuses, limit, offset]).fetchall()
    return {"total": total, "limit": limit, "offset": offset, "items": [_row(r) for r in rows]}


def get_item(conn, item_id: int) -> dict:
    r = conn.execute(f"{_SELECT} WHERE ki.id=?", (item_id,)).fetchone()
    if not r:
        raise NotFound(f"знание {item_id} не найдено")
    d = _row(r)
    d["reviews"] = [dict(x) for x in conn.execute(
        "SELECT check_name, passed, detail, created_at FROM reviews WHERE knowledge_item_id=? ORDER BY id",
        (item_id,))]
    return d


def publish_item(conn, item_id: int, by: str) -> None:
    """Публикация возможна только из 'passed', если документ актуален и все проверки пройдены."""
    with tx(conn):
        item = conn.execute(
            "SELECT ki.status, d.superseded FROM knowledge_items ki "
            "JOIN documents d ON d.id=ki.document_id WHERE ki.id=?", (item_id,)).fetchone()
        if not item:
            raise NotFound(f"знание {item_id} не найдено")
        if item["status"] != "passed":
            raise StateError(f"публикация невозможна из статуса '{item['status']}'")
        if item["superseded"]:
            raise StateError("документ-источник заменён новой версией")
        reviews = conn.execute(
            "SELECT check_name, passed, detail FROM reviews WHERE knowledge_item_id=? ORDER BY id",
            (item_id,)).fetchall()
        if not reviews or any(not r["passed"] for r in reviews):
            raise StateError("Quality Gate не пройден")
        mode = "auto" if by == "auto" else "manual"
        now = now_iso()
        conn.execute("UPDATE knowledge_items SET status='published', updated_at=? WHERE id=?",
                     (now, item_id))
        conn.execute("INSERT INTO publications(knowledge_item_id, mode, gate_json, published_at) "
                     "VALUES(?,?,?,?)", (item_id, mode, jdump([dict(r) for r in reviews]), now))


def reject_item(conn, item_id: int, reason: str = "") -> str:
    """candidate/passed/conflict -> rejected; published -> withdrawn."""
    with tx(conn):
        item = conn.execute("SELECT status FROM knowledge_items WHERE id=?", (item_id,)).fetchone()
        if not item:
            raise NotFound(f"знание {item_id} не найдено")
        st = item["status"]
        if st in ("rejected", "withdrawn"):
            raise StateError(f"уже в статусе '{st}'")
        new = "withdrawn" if st == "published" else "rejected"
        now = now_iso()
        if st == "published":
            conn.execute("UPDATE publications SET withdrawn_at=? WHERE knowledge_item_id=? "
                         "AND withdrawn_at IS NULL", (now, item_id))
        conn.execute("UPDATE knowledge_items SET status=?, updated_at=? WHERE id=?", (new, now, item_id))
        conn.execute("INSERT INTO reviews(knowledge_item_id, check_name, passed, detail, created_at) "
                     "VALUES(?,?,?,?,?)", (item_id, "manual_decision", 0, (reason or "отклонено вручную")[:500], now))
        return new
