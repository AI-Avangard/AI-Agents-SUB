"""Verification Engine: детерминированный Quality Gate.
Модель только предлагает кандидатов; решение принимают проверяемые правила:
  source      - чанк-источник существует, документ актуален, чанк не помечен как injection
  quote       - дословная цитата найдена в чанке (после нормализации пробелов/кавычек/регистра)
  support     - числа из утверждения есть в цитате; >=60% значимых слов утверждения есть в цитате
  quality     - длина и форма утверждения
  injection   - в утверждении/цитате нет шаблонов prompt injection
  pii         - в утверждении нет e-mail/телефона/номера карты
  rights      - источник разрешён к публикации, документ не ограничен
  duplicate   - такого утверждения нет среди актуальных passed/published
  conflict    - нет противоречащих утверждений по той же теме в других актуальных документах
"""
from __future__ import annotations

import re

from ..db import tx
from ..pipeline.injection import detect_injection
from ..textnorm import normalize_for_match
from ..util import now_iso

SUPPORT_MIN = 0.6
QUOTE_MIN, QUOTE_MAX = 15, 600
CLAIM_MIN, CLAIM_MAX = 20, 500

_NUM = re.compile(r"\d+(?:[.,]\d+)?")
_WORD = re.compile(r"\w+", re.U)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\d)(?:\+?\d[\s().-]?){10,15}(?!\d)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def topic_key(topic: str) -> str:
    t = re.sub(r"[^\w\s]", " ", normalize_for_match(topic or ""))
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) >= 3 else ""


def claim_hash(claim: str) -> str:
    import hashlib
    t = re.sub(r"[^\w\s]", " ", normalize_for_match(claim))
    return hashlib.sha256(re.sub(r"\s+", " ", t).strip().encode("utf-8")).hexdigest()


def _numbers(s: str) -> set[str]:
    return {n.replace(",", ".") for n in _NUM.findall(s)}


def support_ratio(claim: str, quote: str) -> float:
    sig = [w for w in _WORD.findall(normalize_for_match(claim)) if len(w) >= 4 and not w.isdigit()]
    if not sig:
        return 1.0
    stems = {w[:5] for w in _WORD.findall(normalize_for_match(quote))}
    return sum(1 for w in sig if w[:5] in stems) / len(sig)


def _has_pii(s: str) -> bool:
    return bool(_EMAIL.search(s) or _PHONE.search(s) or _CARD.search(s))


class VerificationEngine:
    def __init__(self, db, settings):
        self.db = db
        self.mode = settings["publication"]["mode"]

    def verify_document(self, document_id: int) -> dict:
        conn = self.db.conn()
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM knowledge_items WHERE document_id=? AND status='candidate' ORDER BY id",
            (document_id,))]
        res = {"passed": 0, "rejected": 0, "conflict": 0, "published": 0}
        for i in ids:
            status = self.verify_item(i)
            res[status] = res.get(status, 0) + 1
        if self.mode == "auto":
            from ..knowledge.service import publish_item
            from ..errors import StateError
            for i in ids:
                row = conn.execute("SELECT status FROM knowledge_items WHERE id=?", (i,)).fetchone()
                if row and row["status"] == "passed":
                    try:
                        publish_item(conn, i, "auto")
                        res["passed"] -= 1
                        res["published"] += 1
                    except StateError:
                        pass
        return res

    def verify_item(self, item_id: int) -> str:
        conn = self.db.conn()
        with tx(conn):
            it = conn.execute(
                "SELECT ki.*, c.text AS chunk_text, c.flagged, c.flag_reason, "
                "d.superseded, d.restricted, s.allow_publish "
                "FROM knowledge_items ki JOIN chunks c ON c.id=ki.chunk_id "
                "JOIN documents d ON d.id=ki.document_id JOIN sources s ON s.id=d.source_id "
                "WHERE ki.id=?", (item_id,)).fetchone()
            if it is None or it["status"] not in ("candidate", "passed", "conflict"):
                return it["status"] if it else "missing"
            checks: list[tuple[str, bool, str]] = []
            claim, quote = it["claim"], it["quote"]

            ok = not it["superseded"] and not it["flagged"]
            checks.append(("source", ok, "" if ok else
                           "документ заменён" if it["superseded"] else f"чанк помечен: {it['flag_reason']}"))

            nq = normalize_for_match(quote)
            in_src = len(nq) >= QUOTE_MIN and len(nq) <= QUOTE_MAX and nq in normalize_for_match(it["chunk_text"])
            checks.append(("quote", in_src, "" if in_src else
                           "цитата не найдена в источнике или недопустимой длины"))

            miss = _numbers(claim) - _numbers(quote)
            ratio = support_ratio(claim, quote)
            sup = not miss and ratio >= SUPPORT_MIN
            checks.append(("support", sup, f"ratio={ratio:.2f}" + (f"; числа вне цитаты: {sorted(miss)}" if miss else "")))

            q_ok = (CLAIM_MIN <= len(claim) <= CLAIM_MAX) and not claim.rstrip().endswith("?")
            checks.append(("quality", q_ok, "" if q_ok else "длина/форма утверждения"))

            inj = detect_injection(claim) or detect_injection(quote)
            checks.append(("injection", inj is None, inj or ""))

            pii = _has_pii(claim)
            checks.append(("pii", not pii, "персональные данные в утверждении" if pii else ""))

            rights = bool(it["allow_publish"]) and not it["restricted"]
            checks.append(("rights", rights, "" if rights else "источник не разрешён к публикации"))

            hard_fail = any(not ok for _, ok, _ in checks)

            dup = conn.execute(
                "SELECT ki.id FROM knowledge_items ki JOIN documents d ON d.id=ki.document_id "
                "WHERE ki.claim_hash=? AND ki.id<>? AND d.superseded=0 "
                "AND ki.status IN ('passed','published') LIMIT 1", (it["claim_hash"], item_id)).fetchone()
            checks.append(("duplicate", dup is None, f"дубликат #{dup['id']}" if dup else ""))

            conflicts = []
            if it["topic_key"] and not hard_fail and not dup:
                conflicts = conn.execute(
                    "SELECT ki.id, ki.status FROM knowledge_items ki JOIN documents d ON d.id=ki.document_id "
                    "WHERE ki.topic_key=? AND ki.claim_hash<>? AND ki.document_id<>? AND d.superseded=0 "
                    "AND ki.status IN ('passed','published')",
                    (it["topic_key"], it["claim_hash"], it["document_id"])).fetchall()
            checks.append(("conflict", not conflicts,
                           ("противоречит: " + ", ".join(f"#{c['id']}({c['status']})" for c in conflicts))
                           if conflicts else ""))

            if hard_fail or dup:
                status = "rejected"
            elif conflicts:
                status = "conflict"
            else:
                status = "passed"

            now = now_iso()
            conn.execute("DELETE FROM reviews WHERE knowledge_item_id=?", (item_id,))
            conn.executemany(
                "INSERT INTO reviews(knowledge_item_id, check_name, passed, detail, created_at) VALUES(?,?,?,?,?)",
                [(item_id, n, int(ok), d, now) for n, ok, d in checks])
            conn.execute("UPDATE knowledge_items SET status=?, updated_at=? WHERE id=?", (status, now, item_id))
            if status == "conflict":  # симметрия: непубликованные противоречащие тоже требуют решения
                for c in conflicts:
                    if c["status"] == "passed":
                        conn.execute("UPDATE knowledge_items SET status='conflict', updated_at=? WHERE id=?",
                                     (now, c["id"]))
                        conn.execute("INSERT INTO reviews(knowledge_item_id, check_name, passed, detail, created_at) "
                                     "VALUES(?,?,?,?,?)", (c["id"], "conflict", 0, f"противоречит #{item_id}", now))
            return status
