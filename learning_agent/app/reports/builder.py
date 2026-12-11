"""Отчёт по заданию: счётчики, ошибки, доказательства (цитаты и источники)."""
from __future__ import annotations

import json
from datetime import datetime

from ..db import kv_set
from ..util import jload, now_iso


def _counts(conn, table: str, col: str = "status") -> dict:
    return {r[0]: r[1] for r in conn.execute(f"SELECT {col}, COUNT(*) FROM {table} GROUP BY {col}")}


def build_report(db, settings, job_id: int) -> str:
    conn = db.conn()
    job = conn.execute("SELECT * FROM ingestion_jobs WHERE id=?", (job_id,)).fetchone()
    stats = jload(job["stats_json"], {}) if job else {}
    evidence = [dict(r) for r in conn.execute(
        "SELECT ki.id, ki.status, ki.claim, ki.quote, d.title AS document, d.version, s.name AS source, "
        "s.locator, s.sha256 AS source_sha256 FROM knowledge_items ki "
        "JOIN documents d ON d.id=ki.document_id JOIN sources s ON s.id=d.source_id "
        "WHERE ki.status IN ('passed','published','conflict') ORDER BY ki.updated_at DESC LIMIT 50")]
    failed_docs = [dict(r) for r in conn.execute(
        "SELECT id, source_key, error FROM documents WHERE status='failed' ORDER BY id DESC LIMIT 50")]
    errors = [dict(r) for r in conn.execute(
        "SELECT level, event, detail_json, created_at FROM task_events WHERE job_id=? AND level IN ('error','warning') "
        "ORDER BY id LIMIT 100", (job_id,))]
    report = {
        "generated_at": now_iso(),
        "job": {k: job[k] for k in ("id", "type", "status", "attempts", "error", "started_at", "finished_at")} if job else None,
        "stats": stats,
        "totals": {"documents": _counts(conn, "documents"), "knowledge_items": _counts(conn, "knowledge_items"),
                   "jobs": _counts(conn, "ingestion_jobs")},
        "errors": errors, "failed_documents": failed_docs, "evidence": evidence,
    }
    out_dir = settings.path("reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = out_dir / f"report_{job_id}_{stamp}"
    jp = base.with_suffix(".json")
    jp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = [f"# Отчёт по заданию #{job_id}", f"Сформирован: {report['generated_at']}",
          f"Статус: {job['status'] if job else '?'}  Ошибка: {job['error'] if job else ''}", "",
          "## Итоги", f"Документы: {report['totals']['documents']}",
          f"Знания: {report['totals']['knowledge_items']}", "", "## Ошибки"]
    md += [f"- [{e['level']}] {e['event']}: {e['detail_json']}" for e in errors] or ["нет"]
    md += ["", "## Доказательства (последние)"]
    for ev in evidence[:20]:
        md.append(f"- #{ev['id']} [{ev['status']}] {ev['claim']}\n  > {ev['quote']}\n  источник: {ev['source']} / {ev['document']} v{ev['version']}")
    base.with_suffix(".md").write_text("\n".join(md), encoding="utf-8")
    kv_set(conn, "latest_report", str(jp))
    return str(jp)
