"""Learning Agent integration for ARCH AI v0.1 (same FastAPI app/session)."""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from learning_agent.app.bootstrap import build_services
from learning_agent.app.config import load_settings
from learning_agent.app.knowledge import service as knowledge_service
from learning_agent.app.scheduler import jobs
from learning_agent.app.scheduler.worker import JobWorker

BASE = Path(__file__).resolve().parent.parent
LEARNING_ROOT = BASE / "learning_agent"
ALLOWED_SUFFIXES = {".pdf", ".docx", ".xlsx", ".txt", ".md", ".markdown"}


class JobRequest(BaseModel):
    type: str = Field(pattern="^(import|process|full)$")


def start_learning_runtime():
    """Build isolated Learning Agent services and one serial worker; no second web server."""
    data_root = Path(os.getenv("ARCH_DATA_DIR", str(BASE / "data"))).resolve()
    learning_data = data_root / "learning"
    paths = {
        "inbox": str(learning_data / "inbox"),
        "processing": str(learning_data / "processing"),
        "staging": str(learning_data / "staging"),
        "rejected": str(learning_data / "rejected"),
        "reports": str(learning_data / "reports"),
        "db": str(learning_data / "learning.db"),
        "migrations": str(LEARNING_ROOT / "database" / "migrations"),
        "logs": str(learning_data / "logs"),
        "backups": str(learning_data / "backups"),
    }
    settings = load_settings(root=LEARNING_ROOT, overrides={
        "paths": paths,
        "scheduler": {"enabled": False},
        "publication": {"mode": "manual"},
        "rights": {"local_allow_publish": True, "chatgpt_allow_publish": True},
    })
    services = build_services(settings)
    worker = JobWorker(services)
    worker.start()
    return {"services": services, "worker": worker}


def stop_learning_runtime(runtime):
    if not runtime:
        return
    worker = runtime.get("worker")
    services = runtime.get("services")
    if worker and worker.is_alive():
        worker.stop()
        worker.join(timeout=15)
    if services:
        services.db.close_all()


def create_learning_router(current_user_dep):
    router = APIRouter(prefix="/api/knowledge", tags=["Knowledge Base"])

    def get_runtime(request: Request):
        runtime = getattr(request.app.state, "learning_runtime", None)
        if not runtime:
            raise HTTPException(503, "Модуль базы знаний не запущен")
        return runtime

    def require_admin(user=Depends(current_user_dep)):
        if user.get("role") != "admin":
            raise HTTPException(403, "Операция доступна только администратору")
        return user

    @router.get("/status")
    def status(runtime=Depends(get_runtime), user=Depends(current_user_dep)):
        s = runtime["services"]
        conn = s.db.conn()
        def counts(table):
            return {r[0]: r[1] for r in conn.execute(f"SELECT status, COUNT(*) FROM {table} GROUP BY status")}
        return {
            "database": "ok",
            "documents": counts("documents"),
            "knowledge": counts("knowledge_items"),
            "jobs": counts("ingestion_jobs"),
            "worker_alive": runtime["worker"].is_alive(),
            "current_job": runtime["worker"].current_job,
            "ollama": s.llm.ping(),
            "qdrant": s.store.ping(),
            "publication_mode": s.settings["publication"]["mode"],
        }

    @router.post("/upload", status_code=202)
    async def upload_document(file: UploadFile = File(...), runtime=Depends(get_runtime), user=Depends(require_admin)):
        original = Path((file.filename or "document").replace("\\", "/")).name
        suffix = Path(original).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            raise HTTPException(415, "Поддерживаются PDF, DOCX, XLSX, TXT и MD")
        max_mb = min(int(os.getenv("ARCH_MAX_UPLOAD_MB", "50")), int(runtime["services"].settings["limits"]["max_file_mb"]))
        payload = await file.read(max_mb * 1024 * 1024 + 1)
        if not payload:
            raise HTTPException(400, "Файл пустой")
        if len(payload) > max_mb * 1024 * 1024:
            raise HTTPException(413, f"Файл превышает лимит {max_mb} МБ")
        inbox = runtime["services"].settings.path("inbox")
        inbox.mkdir(parents=True, exist_ok=True)
        stored = f"{uuid.uuid4().hex}{suffix}"
        target = inbox / stored
        target.write_bytes(payload)
        try:
            conn = runtime["services"].db.conn()
            job_id = jobs.create_job(conn, "import", {"kind": "local", "path": stored})
            runtime["worker"].wake()
            with __import__("sqlite3").connect(os.getenv("ARCH_DATA_DIR", str(BASE / "data")) + "/arch_ai.sqlite3") as arch_db:
                arch_db.execute("""CREATE TABLE IF NOT EXISTS knowledge_uploads(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    learning_job_id INTEGER NOT NULL,
                    uploader_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    original_name TEXT NOT NULL, stored_name TEXT NOT NULL,
                    size INTEGER NOT NULL, uploaded_at TEXT NOT NULL)""")
                from datetime import datetime, timezone
                arch_db.execute("INSERT INTO knowledge_uploads(learning_job_id,uploader_id,original_name,stored_name,size,uploaded_at) VALUES(?,?,?,?,?,?)",
                    (job_id, user["id"], original, stored, len(payload), datetime.now(timezone.utc).isoformat()))
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return {"job_id": job_id, "status": "queued", "filename": original, "size": len(payload)}

    @router.post("/process", status_code=202)
    def process_pending(runtime=Depends(get_runtime), user=Depends(require_admin)):
        conn = runtime["services"].db.conn()
        job_id = jobs.create_job(conn, "process", {})
        runtime["worker"].wake()
        return {"job_id": job_id, "status": "queued"}

    @router.get("/jobs")
    def list_jobs(status: str | None = None, limit: int = 30, offset: int = 0,
                  runtime=Depends(get_runtime), user=Depends(require_admin)):
        if status and status not in ("queued", "running", "done", "failed"):
            raise HTTPException(400, "Недопустимый статус задания")
        return jobs.list_jobs(runtime["services"].db.conn(), status, max(1, min(limit, 100)), max(0, offset))

    @router.get("/jobs/{job_id}")
    def get_job(job_id: int, runtime=Depends(get_runtime), user=Depends(require_admin)):
        return jobs.get_job(runtime["services"].db.conn(), job_id)

    @router.post("/jobs/{job_id}/retry", status_code=202)
    def retry_job(job_id: int, runtime=Depends(get_runtime), user=Depends(require_admin)):
        jobs.retry_job(runtime["services"].db.conn(), job_id)
        runtime["worker"].wake()
        return {"job_id": job_id, "status": "queued"}

    @router.get("/staging")
    def staging(limit: int = 50, offset: int = 0, runtime=Depends(get_runtime), user=Depends(require_admin)):
        return knowledge_service.list_items(runtime["services"].db.conn(), ["candidate", "passed", "conflict"], max(1, min(limit, 100)), max(0, offset))

    @router.get("/published")
    def published(limit: int = 50, offset: int = 0, runtime=Depends(get_runtime), user=Depends(current_user_dep)):
        return knowledge_service.list_items(runtime["services"].db.conn(), ["published"], max(1, min(limit, 100)), max(0, offset))

    @router.get("/items/{item_id}")
    def get_item(item_id: int, runtime=Depends(get_runtime), user=Depends(current_user_dep)):
        item = knowledge_service.get_item(runtime["services"].db.conn(), item_id)
        if item["status"] != "published" and user.get("role") != "admin":
            raise HTTPException(404, "Знание не найдено")
        return item

    @router.post("/items/{item_id}/publish")
    def publish_item(item_id: int, runtime=Depends(get_runtime), user=Depends(require_admin)):
        knowledge_service.publish_item(runtime["services"].db.conn(), item_id, "manual")
        return {"id": item_id, "status": "published"}

    @router.post("/items/{item_id}/reject")
    def reject_item(item_id: int, reason: str = "", runtime=Depends(get_runtime), user=Depends(require_admin)):
        status = knowledge_service.reject_item(runtime["services"].db.conn(), item_id, reason)
        return {"id": item_id, "status": status}

    return router
