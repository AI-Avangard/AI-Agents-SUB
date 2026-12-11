from __future__ import annotations

from .util import jdump, now_iso


def log_event(conn, job_id, level: str, event: str, detail=None) -> None:
    try:
        conn.execute(
            "INSERT INTO task_events(job_id, level, event, detail_json, created_at) VALUES(?,?,?,?,?)",
            (job_id, level, event, jdump(detail) if detail is not None else None, now_iso()))
    except Exception:  # журнал не должен ломать основную работу
        pass


def save_checkpoint(conn, job_id, stage: str, payload) -> None:
    if job_id is None:
        return
    conn.execute(
        "INSERT INTO checkpoints(job_id, stage, payload_json, updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(job_id, stage) DO UPDATE SET payload_json=excluded.payload_json, "
        "updated_at=excluded.updated_at",
        (job_id, stage, jdump(payload), now_iso()))
