from __future__ import annotations

from ..util import now_iso


def supersede_document(conn, doc_id: int) -> None:
    """Документ заменён новой версией: знания из него снимаются и требуют повторной проверки.
    Вызывать внутри транзакции."""
    now = now_iso()
    conn.execute("UPDATE documents SET superseded=1, updated_at=? WHERE id=?", (now, doc_id))
    conn.execute(
        "UPDATE publications SET withdrawn_at=? WHERE withdrawn_at IS NULL AND knowledge_item_id IN "
        "(SELECT id FROM knowledge_items WHERE document_id=?)", (now, doc_id))
    conn.execute(
        "UPDATE knowledge_items SET status='withdrawn', updated_at=? WHERE document_id=? "
        "AND status IN ('candidate','passed','published','conflict')", (now, doc_id))
