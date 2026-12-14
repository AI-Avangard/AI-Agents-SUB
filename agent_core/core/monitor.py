"""A5 Progress Monitor: тайм-ауты, зависшие и осиротевшие подзадачи, ожидание агентов, состояние агентов."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from agent_core.state import InvalidTransition, transition_subtask
from agent_core.util import age_seconds, iso, now_iso, utcnow


class ProgressMonitor:
    def __init__(self, services: Any, orchestrator: Any) -> None:
        self.s = services
        self.orchestrator = orchestrator

    def recover_on_start(self) -> int:
        """Запросы к модели, прерванные остановкой процесса, помечаются как прерванные."""
        with self.s.store.tx() as con:
            cur = con.execute("UPDATE llm_requests SET status='interrupted', finished_at=? "
                              "WHERE status IN ('queued','running')", (now_iso(),))
            return cur.rowcount

    def check(self) -> bool:
        store = self.s.store
        settings = self.s.settings
        inflight = self.orchestrator.inflight()
        worked = False

        for sub in store.subtasks_with_status(["RUNNING"]):
            key = f"sub:{sub['id']}"
            agent = self.s.registry.get(sub.get("agent_id") or "")
            if key in inflight:
                limit = (agent.timeout if agent else 600) + settings.stuck_grace_seconds
                if agent and agent.executor in ("llm", "report", "code_llm"):
                    limit += settings.llm_queue_timeout
                age = age_seconds(sub.get("heartbeat_at") or sub.get("started_at"))
                if age is not None and age > limit:
                    worked |= self._fail(sub, f"Подзадача зависла: нет активности {int(age)} с (лимит {int(limit)} с)",
                                         "stuck")
                continue
            if sub.get("external_ref"):
                age = age_seconds(sub.get("started_at"))
                if age is not None and age > settings.devteam_run_timeout:
                    worked |= self._fail(sub, f"Внешний запуск {sub['external_ref']} не завершился за "
                                              f"{int(settings.devteam_run_timeout)} с", "external_timeout")
                continue
            # Потока нет — подзадача осталась RUNNING после перезапуска процесса.
            try:
                with store.tx() as con:
                    fresh = con.execute("SELECT status, external_ref, updated_at FROM subtasks WHERE id=?",
                                        (sub["id"],)).fetchone()
                    if (not fresh or fresh["status"] != "RUNNING" or fresh["external_ref"]
                            or fresh["updated_at"] != sub["updated_at"]):
                        continue
                    transition_subtask(con, sub["id"], "QUEUED", reason="Восстановлено после перезапуска",
                                       actor="progress_monitor", expect=["RUNNING"], fields={"next_attempt_at": None})
                    store.finish_assignment(con, sub["id"], "interrupted", "Процесс был перезапущен")
                    store.add_event(con, sub["task_id"], "subtask_recovered",
                                    "Подзадача прервана перезапуском и поставлена в очередь повторно",
                                    subtask_id=sub["id"], agent_id="progress_monitor", level="warning")
                    worked = True
            except InvalidTransition:
                pass

        for sub in store.subtasks_with_status(["WAITING_AGENT"]):
            age = age_seconds(sub.get("waiting_since"))
            if age is not None and age > settings.waiting_agent_timeout:
                reason = (f"Агент недоступен дольше {int(settings.waiting_agent_timeout // 60)} мин: "
                          f"{sub.get('error') or 'причина не указана'}")
                try:
                    with store.tx() as con:
                        transition_subtask(con, sub["id"], "BLOCKED", reason=reason, actor="progress_monitor",
                                           expect=["WAITING_AGENT"], fields={"error": reason})
                        store.add_event(con, sub["task_id"], "subtask_blocked", reason, subtask_id=sub["id"],
                                        agent_id="progress_monitor", level="warning")
                        worked = True
                except InvalidTransition:
                    pass
        return worked

    def _fail(self, sub: dict[str, Any], reason: str, event: str) -> bool:
        store = self.s.store
        try:
            with store.tx() as con:
                transition_subtask(con, sub["id"], "FAILED", reason=reason, actor="progress_monitor",
                                   expect=["RUNNING"], fields={"error": reason})
                store.finish_assignment(con, sub["id"], "failed", reason)
                store.add_event(con, sub["task_id"], event, reason, subtask_id=sub["id"],
                                agent_id="progress_monitor", level="error")
            return True
        except InvalidTransition:
            return False

    # ------------------------------------------------------------------ состояние агентов для интерфейса
    def agent_states(self) -> dict[str, dict[str, Any]]:
        store = self.s.store
        since = iso(utcnow() - timedelta(hours=24))
        running = store.query("SELECT agent_id, task_id FROM subtasks WHERE status='RUNNING' AND agent_id IS NOT NULL")
        waiting = store.query("SELECT agent_id, status FROM subtasks WHERE status IN ('WAITING_AGENT','WAITING_APPROVAL') "
                              "AND agent_id IS NOT NULL")
        phase_tasks = {r["status"]: r["n"] for r in store.query(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE status IN ('ANALYZING','PLANNING','VERIFYING',"
            "'RUNNING','WAITING_AGENT','WAITING_APPROVAL','QUEUED') GROUP BY status")}
        active_tasks = sum(phase_tasks.values())
        states: dict[str, dict[str, Any]] = {}
        for agent in self.s.registry.all():
            tasks = sorted({r["task_id"] for r in running if r["agent_id"] == agent.agent_id})
            stats = store.agent_assignment_stats(agent.agent_id, since)
            recent = store.agent_recent_results(agent.agent_id, 3)
            state = "IDLE"
            note = ""
            if agent.core:
                busy = {"task_analyst": phase_tasks.get("ANALYZING", 0), "planner": phase_tasks.get("PLANNING", 0),
                        "orchestrator": active_tasks, "dispatcher": active_tasks,
                        "progress_monitor": 1}.get(agent.agent_id, 0)
                state = "RUNNING" if busy else "IDLE"
            elif tasks:
                state = "RUNNING"
            elif any(w["agent_id"] == agent.agent_id for w in waiting):
                state = "BLOCKED"
                note = "ожидает агента или решения человека"
            elif recent and recent[0]["status"] == "failed":
                state = "ERROR"
                note = "последний результат — ошибка"
            if not agent.enabled:
                state = "DISABLED"
            states[agent.agent_id] = {"state": state, "note": note, "running_tasks": tasks,
                                      "assignments_24h": sum(stats.values()), "errors_24h": stats.get("failed", 0),
                                      "recent_results": recent}
        return states
