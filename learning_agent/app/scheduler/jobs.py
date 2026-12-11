from __future__ import annotations

from ..db import tx
from ..errors import NotFound, StateError
from ..util import jdump, jload, now_iso

JOB_TYPES = ("import", "process", "full")


def _row(r) -> dict:
    d = dict(r)
    d["params"] = jload(d.pop("params_json"), {})
    d["stats"] = jload(d.pop("stats_json"), None)
    return d


def create_job(conn, type_: str, params: dict | None = None) -> int:
    if type_ not in JOB_TYPES:
        raise StateError(f"неизвестный тип задания: {type_}")
    cur = conn.execute("INSERT INTO ingestion_jobs(type, status, params_json, created_at) VALUES(?, 'queued', ?, ?)",
                       (type_, jdump(params or {}), now_iso()))
    return cur.lastrowid


def get_job(conn, job_id: int) -> dict:
    r = conn.execute("SELECT * FROM ingestion_jobs WHERE id=?", (job_id,)).fetchone()
    if not r:
        raise NotFound(f"задание {job_id} не найдено")
    d = _row(r)
    d["checkpoints"] = [{"stage": c["stage"], "payload": jload(c["payload_json"]), "updated_at": c["updated_at"]}
                        for c in conn.execute("SELECT stage, payload_json, updated_at FROM checkpoints WHERE job_id=?",
                                              (job_id,))]
    d["events"] = [dict(e) for e in conn.execute(
        "SELECT level, event, detail_json, created_at FROM task_events WHERE job_id=? ORDER BY id DESC LIMIT 50",
        (job_id,))]
    return d


def list_jobs(conn, status: str | None = None, limit: int = 50, offset: int = 0) -> dict:
    where, args = ("WHERE status=?", [status]) if status else ("", [])
    total = conn.execute(f"SELECT COUNT(*) FROM ingestion_jobs {where}", args).fetchone()[0]
    rows = conn.execute(f"SELECT * FROM ingestion_jobs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                        [*args, limit, offset]).fetchall()
    return {"total": total, "limit": limit, "offset": offset, "items": [_row(r) for r in rows]}


def retry_job(conn, job_id: int) -> None:
    with tx(conn):
        r = conn.execute("SELECT status FROM ingestion_jobs WHERE id=?", (job_id,)).fetchone()
        if not r:
            raise NotFound(f"задание {job_id} не найдено")
        if r["status"] != "failed":
            raise StateError(f"повтор возможен только для failed, сейчас '{r['status']}'")
        conn.execute("UPDATE ingestion_jobs SET status='queued', error=NULL, finished_at=NULL WHERE id=?", (job_id,))


def has_active_job(conn, type_: str) -> bool:
    return conn.execute("SELECT 1 FROM ingestion_jobs WHERE type=? AND status IN ('queued','running') LIMIT 1",
                        (type_,)).fetchone() is not None
