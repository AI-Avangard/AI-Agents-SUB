"""Воркер заданий (один поток: задания не конкурируют за Ollama) и ночной планировщик."""
from __future__ import annotations

import logging
import threading
import traceback
from datetime import datetime

from ..collector.importer import Importer
from ..db import kv_get, kv_set, tx
from ..errors import ConfigMismatch, ServiceUnavailable
from ..events import log_event, save_checkpoint
from ..pipeline.runner import PipelineRunner
from ..reports.builder import build_report
from ..util import jdump, jload, now_iso
from . import jobs

log = logging.getLogger(__name__)


class JobWorker(threading.Thread):
    def __init__(self, services):
        super().__init__(name="job-worker", daemon=True)
        self.s = services
        self._wake = threading.Event()
        self._halt = threading.Event()
        self.current_job: int | None = None

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._halt.set()
        self._wake.set()

    def recover(self) -> int:
        """Задания, прерванные остановкой процесса, возвращаются в очередь."""
        conn = self.s.db.conn()
        with tx(conn):
            rows = conn.execute("SELECT id FROM ingestion_jobs WHERE status='running'").fetchall()
            conn.execute("UPDATE ingestion_jobs SET status='queued', started_at=NULL WHERE status='running'")
            conn.execute("UPDATE agent_runs SET status='failed', error='interrupted', finished_at=? "
                         "WHERE status='running'", (now_iso(),))
        for r in rows:
            log_event(conn, r["id"], "warning", "recovered_after_interrupt")
        return len(rows)

    def claim(self) -> int | None:
        conn = self.s.db.conn()
        with tx(conn):
            r = conn.execute("SELECT id FROM ingestion_jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not r:
                return None
            conn.execute("UPDATE ingestion_jobs SET status='running', started_at=?, attempts=attempts+1, "
                         "finished_at=NULL WHERE id=?", (now_iso(), r["id"]))
            return r["id"]

    def run(self) -> None:
        try:
            self.recover()
        except Exception:
            log.exception("recover failed")
        while not self._halt.is_set():
            try:
                job_id = self.claim()
            except Exception:
                log.exception("claim failed")
                job_id = None
            if job_id is None:
                self._wake.wait(timeout=2.0)
                self._wake.clear()
                continue
            self.current_job = job_id
            try:
                self.run_job(job_id)
            except Exception:
                log.exception("run_job crashed")
            finally:
                self.current_job = None

    def run_job(self, job_id: int) -> None:
        conn = self.s.db.conn()
        row = conn.execute("SELECT type, params_json FROM ingestion_jobs WHERE id=?", (job_id,)).fetchone()
        type_, params = row["type"], jload(row["params_json"], {})
        run_id = conn.execute("INSERT INTO agent_runs(job_id, agent, status, started_at) VALUES(?, ?, 'running', ?)",
                              (job_id, f"learning-agent:{type_}", now_iso())).lastrowid
        stats: dict = {}
        error, status = None, "done"
        runner = None
        try:
            if type_ in ("import", "full"):
                imp = Importer(self.s.db, self.s.settings, job_id, params.get("allow_publish"))
                if type_ == "full":
                    stats["import"] = imp.import_inbox()
                elif params.get("kind") == "chatgpt":
                    stats["import"] = imp.import_chatgpt(params.get("path"))
                else:
                    stats["import"] = imp.import_local(params.get("path"))
                save_checkpoint(conn, job_id, "import", stats["import"])
            if type_ in ("process", "full"):
                runner = PipelineRunner(self.s.db, self.s.settings, self.s.llm, self.s.store, job_id)
                stats["process"] = runner.process_pending()
        except (ServiceUnavailable, ConfigMismatch) as e:
            status = "failed"
            error = f"{'service_unavailable' if isinstance(e, ServiceUnavailable) else 'config_mismatch'}: {e}"
            if runner is not None:
                stats["process"] = runner.stats
        except Exception as e:
            status = "failed"
            error = f"{type(e).__name__}: {e}"
            log.error("job %s failed\n%s", job_id, traceback.format_exc())
            if runner is not None:
                stats["process"] = runner.stats
        conn.execute("UPDATE ingestion_jobs SET status=?, error=?, stats_json=?, finished_at=? WHERE id=?",
                     (status, error, jdump(stats), now_iso(), job_id))
        conn.execute("UPDATE agent_runs SET status=?, error=?, stats_json=?, finished_at=? WHERE id=?",
                     (status, error, jdump(stats), now_iso(), run_id))
        log_event(conn, job_id, "info" if status == "done" else "error", f"job_{status}", {"error": error})
        try:
            build_report(self.s.db, self.s.settings, job_id)
        except Exception:
            log.exception("report failed")


class NightlyScheduler(threading.Thread):
    """Раз в сутки (первый тик после nightly_start) создаёт задание 'full'. Пауза хранится в БД."""

    def __init__(self, services, worker: JobWorker, now_fn=datetime.now):
        super().__init__(name="scheduler", daemon=True)
        self.s, self.worker, self.now_fn = services, worker, now_fn
        self._halt = threading.Event()
        cfg = services.settings["scheduler"]
        self.enabled = bool(cfg["enabled"])
        self.tick_sec = float(cfg["tick_sec"])
        self.hh, self.mm = (int(x) for x in str(cfg["nightly_start"]).split(":"))

    def stop(self) -> None:
        self._halt.set()

    def is_paused(self) -> bool:
        return kv_get(self.s.db.conn(), "scheduler_paused", "0") == "1"

    def set_paused(self, paused: bool) -> None:
        kv_set(self.s.db.conn(), "scheduler_paused", "1" if paused else "0")

    def next_run(self) -> str | None:
        if not self.enabled or self.is_paused():
            return None
        now = self.now_fn()
        due = now.replace(hour=self.hh, minute=self.mm, second=0, microsecond=0)
        last = kv_get(self.s.db.conn(), "scheduler_last_run")
        if now >= due and last != now.date().isoformat():
            return "pending"
        if now >= due:
            from datetime import timedelta
            due += timedelta(days=1)
        return due.isoformat(timespec="minutes")

    def tick(self) -> int | None:
        if not self.enabled or self.is_paused():
            return None
        conn = self.s.db.conn()
        now = self.now_fn()
        due = now.replace(hour=self.hh, minute=self.mm, second=0, microsecond=0)
        today = now.date().isoformat()
        if now < due or kv_get(conn, "scheduler_last_run") == today:
            return None
        if jobs.has_active_job(conn, "full"):
            return None
        job_id = jobs.create_job(conn, "full", {"scheduled": True})
        kv_set(conn, "scheduler_last_run", today)
        log_event(conn, job_id, "info", "scheduled_job_created")
        self.worker.wake()
        return job_id

    def run(self) -> None:
        while not self._halt.wait(self.tick_sec):
            try:
                self.tick()
            except Exception:
                log.exception("scheduler tick failed")
