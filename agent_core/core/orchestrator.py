"""A1 Orchestrator: управляет процессом и состояниями задачи, но сам работу подзадач не выполняет.

Один управляющий поток вызывает tick(); тяжёлая работа (модель, инструменты) идёт в пуле
рабочих потоков. Истина о состоянии — только Agent DB: все переходы атомарны и условны,
поэтому после перезапуска процесс продолжается с того места, где остановился.
"""
from __future__ import annotations

import logging
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from agent_core.core.analyst import TaskAnalyst
from agent_core.core.dispatcher import Dispatcher
from agent_core.core.final_report import render_final_report
from agent_core.core.planner import Planner, normalize_plan, validate_plan
from agent_core.executors import AgentJob, AgentUnavailable, NonRetryableError, StepResult
from agent_core.results import RESULT_SCHEMA, evidence, make_result
from agent_core.schema import validate
from agent_core.state import (SUBTASK_FINAL, TASK_FINAL, InvalidTransition, transition_subtask,
                              transition_task)
from agent_core.tools import (ApprovalRequired, ToolContext, ToolNotFound, ToolParamsInvalid,
                              ToolPermissionDenied)
from agent_core.util import after_seconds, dumps, loads, new_id, now_iso, parse_iso, utcnow

log = logging.getLogger("arch.agent_core.orchestrator")

SECURITY_ERRORS = (ToolPermissionDenied, ApprovalRequired, ToolNotFound, ToolParamsInvalid)
# Этапы с последствиями: изменение кода и запуск кода проекта (тесты). В режиме risky план с ними утверждает человек.
RISKY_ROLES = {"development", "test_execution"}


def _due(row: dict[str, Any]) -> bool:
    moment = parse_iso(row.get("next_attempt_at"))
    return moment is None or moment <= utcnow()


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class Orchestrator:
    def __init__(self, services: Any, inline: bool = False) -> None:
        self.s = services
        self.inline = inline
        self._pool = None if inline else ThreadPoolExecutor(max_workers=services.settings.worker_threads,
                                                            thread_name_prefix="agent-core")
        self._inflight: set[str] = set()
        self._lock = threading.Lock()
        self.analyst = TaskAnalyst(services)
        self.planner = Planner(services)
        self.dispatcher = Dispatcher(services)

    # ------------------------------------------------------------------ потоки
    def inflight(self) -> set[str]:
        with self._lock:
            return set(self._inflight)

    def _claim(self, key: str) -> bool:
        with self._lock:
            if key in self._inflight:
                return False
            self._inflight.add(key)
            return True

    def _release(self, key: str) -> None:
        with self._lock:
            self._inflight.discard(key)

    def _submit(self, key: str, fn: Callable[..., None], *args: Any, claimed: bool = False) -> bool:
        if not claimed and not self._claim(key):
            return False

        def runner() -> None:
            try:
                fn(*args)
            except Exception as exc:  # noqa: BLE001 — сбой одной задачи не останавливает ядро
                log.exception("Agent Core job %s failed", key)
                task_id = args[0] if args and isinstance(args[0], str) else None
                self.s.store.add_event(None, task_id, "internal_error", _err(exc),
                                       {"key": key, "traceback": traceback.format_exc()[-4000:]}, level="error")
            finally:
                self._release(key)
                self.s.wake()

        if self.inline or self._pool is None:
            runner()
        else:
            self._pool.submit(runner)
        return True

    def shutdown(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ главный цикл
    def tick(self) -> bool:
        worked = False
        inflight = self.inflight()
        store = self.s.store

        for task in store.tasks_with_status(["CREATED", "ANALYZING"]):
            if f"task:{task['id']}" not in inflight and _due(task) and not task["cancel_requested"]:
                worked |= self._submit(f"task:{task['id']}", self._phase_analyze, task["id"])
        for task in store.tasks_with_status(["PLANNING"]):
            if f"task:{task['id']}" not in inflight and _due(task) and not task["cancel_requested"]:
                worked |= self._submit(f"task:{task['id']}", self._phase_plan, task["id"])
        for task in store.tasks_with_status(["VERIFYING"]):
            if f"task:{task['id']}" not in inflight and _due(task) and not task["cancel_requested"]:
                worked |= self._submit(f"task:{task['id']}", self._phase_verify, task["id"])

        for task in store.tasks_with_status(["QUEUED"]):
            try:
                with store.tx() as con:
                    transition_task(con, task["id"], "RUNNING", reason="Запуск выполнения плана",
                                    expect=["QUEUED"])
                    store.add_event(con, task["id"], "execution_started", "Выполнение плана начато",
                                    agent_id="orchestrator")
                worked = True
            except InvalidTransition:
                pass

        for task in store.tasks_with_status(["RUNNING", "WAITING_AGENT", "WAITING_APPROVAL"]):
            if task["status"] == "WAITING_APPROVAL" and self._has_task_level_approval(task["id"]):
                continue
            worked |= self._advance(task)
        return worked

    def _has_task_level_approval(self, task_id: str) -> bool:
        pending = self.s.store.approvals_for_tasks([task_id], status="PENDING")
        return any(a["kind"] in ("plan", "result") for a in pending)

    # ------------------------------------------------------------------ фазы задачи
    def _phase_failure(self, task_id: str, phase: str, exc: BaseException) -> None:
        store = self.s.store
        task = store.get_task(task_id)
        if not task or task["status"] != phase:
            return
        attempts = int(task["phase_attempts"]) + 1
        retryable = getattr(exc, "retryable", True)
        with store.tx() as con:
            if retryable and attempts < self.s.settings.max_phase_attempts:
                delay = self.s.settings.retry_backoff_seconds * attempts
                store.update_task(con, task_id, phase_attempts=attempts, next_attempt_at=after_seconds(delay),
                                  error=_err(exc))
                store.add_event(con, task_id, "phase_retry_scheduled",
                                f"{phase}: ошибка, повтор через {delay:.0f} с (попытка {attempts + 1})",
                                {"error": _err(exc)}, level="warning")
            else:
                transition_task(con, task_id, "FAILED", reason=f"{phase}: {exc}", expect=[phase],
                                fields={"error": _err(exc)})
                store.add_event(con, task_id, "task_failed", f"{phase}: {exc}", level="error")

    def _author_lost_access(self, task: dict[str, Any], phase: str) -> bool:
        """Права автора проверяются заново перед каждой фазой (проект мог стать недоступен)."""
        if self.s.arch.project_role(int(task["created_by"]), int(task["project_id"])) is not None:
            return False
        reason = "Автор задачи больше не имеет доступа к проекту"
        try:
            with self.s.store.tx() as con:
                transition_task(con, task["id"], "BLOCKED", reason=reason, expect=[phase], fields={"error": reason})
                self.s.store.add_event(con, task["id"], "task_blocked", reason, level="security")
        except InvalidTransition:
            pass
        return True

    def _phase_analyze(self, task_id: str) -> None:
        store = self.s.store
        task = store.get_task(task_id)
        if not task or task["status"] not in ("CREATED", "ANALYZING") or task["cancel_requested"]:
            return
        if task["status"] == "CREATED":
            with store.tx() as con:
                transition_task(con, task_id, "ANALYZING", reason="Task Analyst начал анализ", actor="task_analyst",
                                expect=["CREATED"])
                store.add_event(con, task_id, "analysis_started", "Task Analyst анализирует запрос",
                                agent_id="task_analyst")
            task = store.get_task(task_id)
        if self._author_lost_access(task, "ANALYZING"):
            return
        try:
            analysis, meta = self.analyst.run(task)
        except Exception as exc:  # noqa: BLE001
            self._phase_failure(task_id, "ANALYZING", exc)
            return

        claim = evidence("model_claim", "task_analyst", "Анализ задачи выполнен моделью",
                         ref=f"llm_request:{meta['llm_request_id']}")
        result = make_result(task_id, "task_analyst", "completed", analysis["summary"], data=analysis,
                             evidence_items=[claim])
        supported = [c for c in analysis.get("required_capabilities", []) if c in self.s.available_capabilities(task)]
        try:
            with store.tx() as con:
                store.update_task(con, task_id, analysis_json=dumps(analysis), task_type=analysis["task_type"],
                                  phase_attempts=0, next_attempt_at=None, error=None)
                store.add_result(con, task_id, None, "task_analyst", "analysis", result)
                if not analysis["feasible"] and not supported:
                    reason = ("Задача требует возможностей, которых в системе пока нет: "
                              + ("; ".join(analysis.get("unsupported_needs") or []) or "не указано"))
                    transition_task(con, task_id, "BLOCKED", reason=reason, actor="task_analyst",
                                    expect=["ANALYZING"], fields={"error": reason})
                    store.add_event(con, task_id, "task_blocked", reason, agent_id="task_analyst", level="warning")
                    return
                transition_task(con, task_id, "PLANNING", reason="Анализ завершён", actor="task_analyst",
                                expect=["ANALYZING"])
                store.add_event(con, task_id, "analysis_completed",
                                f"Тип: {analysis['task_type']}, риск: {analysis['risk_level']}. {analysis['summary']}",
                                {"unsupported_needs": analysis.get("unsupported_needs")}, agent_id="task_analyst")
        except InvalidTransition:
            store.add_event(None, task_id, "result_discarded", "Анализ получен после отмены задачи",
                            agent_id="task_analyst")
            return
        self._phase_plan(task_id)

    def _phase_plan(self, task_id: str) -> None:
        store = self.s.store
        task = store.get_task(task_id)
        if not task or task["status"] != "PLANNING" or task["cancel_requested"]:
            return
        if self._author_lost_access(task, "PLANNING"):
            return
        analysis = task.get("analysis") or {}
        roles = set(self.s.planning_roles(task))
        settings = self.s.settings
        store.add_event(None, task_id, "planning_started", "Planner составляет план", agent_id="planner")
        previous: list[str] | None = None
        plan: dict[str, Any] | None = None
        meta: dict[str, Any] = {}
        for attempt in range(1, settings.max_plan_attempts + 1):
            try:
                candidate, meta = self.planner.run(task, analysis, previous)
            except Exception as exc:  # noqa: BLE001
                self._phase_failure(task_id, "PLANNING", exc)
                return
            workspace = (settings.code_workspaces or {}).get(int(task["project_id"]))
            errors = validate_plan(candidate, roles, settings.max_subtasks,
                                   code_root=Path(workspace.path) if workspace is not None else None)
            if not errors:
                plan = candidate
                break
            previous = errors
            store.add_event(None, task_id, "plan_rejected", f"План отклонён проверкой (попытка {attempt})",
                            {"errors": errors}, agent_id="planner", level="warning")
        if plan is None:
            with store.tx() as con:
                reason = "Planner не смог составить корректный план: " + "; ".join((previous or [])[:5])
                transition_task(con, task_id, "FAILED", reason=reason, actor="planner", expect=["PLANNING"],
                                fields={"error": reason})
            return

        plan = normalize_plan(plan, roles)
        items = [{**sub, "id": new_id("sub")} for sub in plan["subtasks"]]
        need_approval = self._plan_needs_approval(analysis, plan)
        claim = evidence("model_claim", "planner", "План составлен моделью и прошёл детерминированную проверку",
                         ref=f"llm_request:{meta.get('llm_request_id')}")
        check = evidence("independent_check", "plan_validator",
                         "Проверены роли, ключи, зависимости и отсутствие циклов")
        result = make_result(task_id, "planner", "completed",
                             f"План из {len(items)} этапов. {plan.get('rationale', '')}".strip(),
                             data=plan, evidence_items=[claim, check])
        try:
            with store.tx() as con:
                con.execute("DELETE FROM subtasks WHERE task_id=?", (task_id,))
                store.insert_subtasks(con, task_id, items)
                store.update_task(con, task_id, plan_json=dumps(plan), phase_attempts=0, next_attempt_at=None,
                                  error=None)
                store.add_result(con, task_id, None, "planner", "plan", result)
                if need_approval:
                    approval_id = new_id("apr")
                    store.create_approval(con, {
                        "id": approval_id, "task_id": task_id, "kind": "plan", "requested_by": "planner",
                        "title": "Утвердить план выполнения задачи?",
                        "details": {"subtasks": [{"key": s["key"], "title": s["title"], "role": s["role"]}
                                                 for s in items],
                                    "risk_level": analysis.get("risk_level")}})
                    transition_task(con, task_id, "WAITING_APPROVAL", reason="План требует подтверждения человека",
                                    actor="planner", expect=["PLANNING"])
                    store.add_event(con, task_id, "approval_requested", "План ожидает подтверждения",
                                    {"approval_id": approval_id}, agent_id="planner")
                else:
                    transition_task(con, task_id, "QUEUED", reason="План готов", actor="planner",
                                    expect=["PLANNING"])
                    store.add_event(con, task_id, "plan_ready", f"План готов: {len(items)} этапов",
                                    {"subtasks": [s["key"] for s in items]}, agent_id="planner")
        except InvalidTransition:
            store.add_event(None, task_id, "result_discarded", "План получен после отмены задачи",
                            agent_id="planner")

    def _plan_needs_approval(self, analysis: dict[str, Any], plan: dict[str, Any]) -> bool:
        mode = self.s.settings.plan_approval
        if mode == "always":
            return True
        if mode == "never":
            return False
        return (analysis.get("risk_level") == "high" or bool(analysis.get("needs_human_plan_approval"))
                or any(s["role"] in RISKY_ROLES for s in plan["subtasks"]))

    # ------------------------------------------------------------------ исполнение подзадач
    def _advance(self, task: dict[str, Any]) -> bool:
        store = self.s.store
        worked = False
        subtasks = store.subtasks(task["id"])
        if not subtasks:
            with store.tx() as con:
                transition_task(con, task["id"], "FAILED", reason="План пуст", fields={"error": "План пуст"})
            return True
        by_key = {s["key"]: s for s in subtasks}
        with store.tx() as con:
            for sub in subtasks:
                if sub["status"] != "PENDING":
                    continue
                deps = [by_key[k]["status"] for k in sub["depends_on"] if k in by_key]
                if all(d == "COMPLETED" for d in deps):
                    transition_subtask(con, sub["id"], "QUEUED", reason="Зависимости выполнены")
                    worked = True
                elif any(d in ("FAILED", "SKIPPED", "CANCELLED") for d in deps):
                    transition_subtask(con, sub["id"], "SKIPPED", reason="Предыдущий этап не выполнен",
                                       fields={"error": "Предыдущий этап не выполнен"})
                    worked = True
        if worked:
            subtasks = store.subtasks(task["id"])

        inflight = self.inflight()
        for sub in subtasks:
            key = f"sub:{sub['id']}"
            if key in inflight or not _due(sub):
                continue
            if sub["status"] in ("QUEUED", "WAITING_AGENT"):
                worked |= self._dispatch(task, sub)
            elif sub["status"] == "RUNNING" and sub.get("external_ref"):
                worked |= self._submit(key, self._execute, task["id"], sub["id"])
        worked |= self._update_task_status(task["id"])
        return worked

    def _dispatch(self, task: dict[str, Any], sub: dict[str, Any]) -> bool:
        store = self.s.store
        decision = self.dispatcher.choose(task, sub)
        if decision.outcome == "assigned" and decision.agent is not None:
            key = f"sub:{sub['id']}"
            if not self._claim(key):
                return False
            approval_decided = False
            if sub.get("approval_id"):
                approval = store.get_approval(sub["approval_id"])
                approval_decided = bool(approval and approval["status"] in ("APPROVED", "REJECTED"))
            attempt = int(sub["attempt"])
            if sub["status"] == "QUEUED" and not approval_decided or attempt == 0:
                attempt += 1
            try:
                with store.tx() as con:
                    transition_subtask(con, sub["id"], "RUNNING", reason=f"Назначен агент {decision.agent.agent_id}",
                                       actor="dispatcher", expect=["QUEUED", "WAITING_AGENT"],
                                       fields={"agent_id": decision.agent.agent_id, "attempt": attempt,
                                               "started_at": now_iso(), "heartbeat_at": now_iso(),
                                               "next_attempt_at": None, "waiting_since": None, "error": None})
                    store.add_assignment(con, task["id"], sub["id"], decision.agent.agent_id, attempt)
                    store.add_event(con, task["id"], "subtask_assigned",
                                    f"«{sub['title']}» → {decision.agent.name} (попытка {attempt})",
                                    subtask_id=sub["id"], agent_id="dispatcher")
            except InvalidTransition:
                self._release(key)
                return False
            return self._submit(key, self._execute, task["id"], sub["id"], claimed=True)

        if decision.outcome == "wait":
            recheck = after_seconds(self.s.settings.waiting_agent_recheck)
            with store.tx() as con:
                if sub["status"] == "QUEUED":
                    transition_subtask(con, sub["id"], "WAITING_AGENT", reason=decision.reason, actor="dispatcher",
                                       expect=["QUEUED"], fields={"waiting_since": now_iso(), "error": decision.reason,
                                                                  "next_attempt_at": recheck})
                    store.add_event(con, task["id"], "waiting_agent", decision.reason, subtask_id=sub["id"],
                                    agent_id="dispatcher", level="warning")
                    return True
                store.update_subtask(con, sub["id"], next_attempt_at=recheck, error=decision.reason)
            return False

        with store.tx() as con:
            transition_subtask(con, sub["id"], "BLOCKED", reason=decision.reason, actor="dispatcher",
                               expect=["QUEUED", "WAITING_AGENT"], fields={"error": decision.reason})
            store.add_event(con, task["id"], "subtask_blocked", decision.reason, subtask_id=sub["id"],
                            agent_id="dispatcher", level="warning")
        return True

    def _inputs(self, task: dict[str, Any], sub: dict[str, Any]) -> list[dict[str, Any]]:
        by_key = {s["key"]: s for s in self.s.store.subtasks(task["id"])}
        inputs = []
        for key in sub["depends_on"]:
            dep = by_key.get(key)
            if not dep:
                continue
            row = self.s.store.latest_result(dep["id"], status="completed")
            payload = (row or {}).get("result") or {}
            inputs.append({"key": key, "title": dep["title"], "role": dep["role"], "agent_id": dep.get("agent_id"),
                           "summary": payload.get("summary", ""), "data": payload.get("data", {}),
                           "warnings": payload.get("warnings", [])})
        return inputs

    def _execute(self, task_id: str, subtask_id: str) -> None:
        store = self.s.store
        task = store.get_task(task_id)
        sub = store.get_subtask(subtask_id)
        if not task or not sub or task["status"] in TASK_FINAL or task["cancel_requested"]:
            return
        if sub["status"] != "RUNNING":
            return
        agent = self.s.registry.get(sub["agent_id"])
        executor = self.s.executors.get(agent.executor) if agent else None
        if agent is None or executor is None:
            self._sub_fail(task, sub, agent, NonRetryableError("Агент или его исполнитель не найден"), retry=False)
            return
        approval = store.get_approval(sub["approval_id"]) if sub.get("approval_id") else None
        if approval and approval["status"] not in ("APPROVED", "REJECTED"):
            approval = None
        ctx = ToolContext(user_id=int(task["created_by"]), project_id=int(task["project_id"]), task_id=task_id,
                          subtask_id=subtask_id, agent=agent, approval_id=approval["id"] if approval else None)
        job = AgentJob(task=task, subtask=sub, agent=agent, inputs=self._inputs(task, sub), ctx=ctx,
                       approval=approval, cancelled=lambda: self._cancelled(task_id),
                       heartbeat=lambda: store.heartbeat(subtask_id))
        try:
            step = executor.step(job)
        except AgentUnavailable as exc:
            self._sub_wait(task, sub, exc)
            return
        except SECURITY_ERRORS as exc:
            self._sub_fail(task, sub, agent, exc, retry=False, level="security")
            return
        except Exception as exc:  # noqa: BLE001
            retry = bool(getattr(exc, "retryable", True)) and not isinstance(exc, NonRetryableError)
            self._sub_fail(task, sub, agent, exc, retry=retry)
            return
        self._apply_step(task, sub, agent, step)

    def _cancelled(self, task_id: str) -> bool:
        task = self.s.store.get_task(task_id)
        return not task or bool(task["cancel_requested"]) or task["status"] in TASK_FINAL

    def _sub_wait(self, task: dict[str, Any], sub: dict[str, Any], exc: AgentUnavailable) -> None:
        store = self.s.store
        try:
            with store.tx() as con:
                transition_subtask(con, sub["id"], "WAITING_AGENT", reason=str(exc), expect=["RUNNING"],
                                   fields={"waiting_since": sub.get("waiting_since") or now_iso(), "error": str(exc),
                                           "next_attempt_at": after_seconds(exc.retry_after)})
                store.finish_assignment(con, sub["id"], "waiting", str(exc))
                store.add_event(con, task["id"], "waiting_agent", str(exc), subtask_id=sub["id"],
                                agent_id=sub.get("agent_id"), level="warning")
        except InvalidTransition:
            pass

    def _sub_fail(self, task: dict[str, Any], sub: dict[str, Any], agent: Any, exc: BaseException, *,
                  retry: bool, level: str = "error") -> None:
        store = self.s.store
        message = _err(exc)
        max_retries = int(agent.max_retries) if agent else 0
        attempt = int(sub["attempt"])
        try:
            with store.tx() as con:
                if retry and attempt <= max_retries:
                    delay = self.s.settings.retry_backoff_seconds * attempt
                    transition_subtask(con, sub["id"], "QUEUED", reason=f"Повтор после ошибки: {exc}",
                                       expect=["RUNNING"], fields={"error": message,
                                                                   "next_attempt_at": after_seconds(delay)})
                    store.finish_assignment(con, sub["id"], "retry", message)
                    store.add_event(con, task["id"], "retry_scheduled",
                                    f"Ошибка, повтор через {delay:.0f} с (выполнено попыток: {attempt} из "
                                    f"{max_retries + 1})", {"error": message}, subtask_id=sub["id"],
                                    agent_id=sub.get("agent_id"), level="warning")
                    return
                result = make_result(task["id"], sub.get("agent_id") or "unknown", "failed",
                                     f"Этап «{sub['title']}» завершился ошибкой", subtask_id=sub["id"],
                                     errors=[message])
                store.add_result(con, task["id"], sub["id"], sub.get("agent_id") or "unknown", "subtask", result)
                transition_subtask(con, sub["id"], "FAILED", reason=message, expect=["RUNNING"],
                                   fields={"error": message})
                store.finish_assignment(con, sub["id"], "failed", message)
                store.add_event(con, task["id"], "subtask_failed", message, subtask_id=sub["id"],
                                agent_id=sub.get("agent_id"), level=level)
        except InvalidTransition:
            store.add_event(None, task["id"], "result_discarded", f"Ошибка после отмены/изменения статуса: {message}",
                            subtask_id=sub["id"])

    def _apply_step(self, task: dict[str, Any], sub: dict[str, Any], agent: Any, step: StepResult) -> None:
        store = self.s.store
        if self._cancelled(task["id"]):
            store.add_event(None, task["id"], "result_discarded", "Результат получен после отмены задачи",
                            subtask_id=sub["id"], agent_id=agent.agent_id)
            return
        if step.result is not None:
            errors = validate(step.result, RESULT_SCHEMA)
            if errors:
                self._sub_fail(task, sub, agent, NonRetryableError(
                    "Агент вернул результат неверной структуры: " + "; ".join(errors[:3])), retry=False)
                return
        try:
            with store.tx() as con:
                for note in step.notes:
                    store.add_event(con, task["id"], "agent_note", note, subtask_id=sub["id"],
                                    agent_id=agent.agent_id)
                if step.status == "completed":
                    store.add_result(con, task["id"], sub["id"], agent.agent_id, "subtask", step.result or {})
                    transition_subtask(con, sub["id"], "COMPLETED", reason="Этап выполнен", actor=agent.agent_id,
                                       expect=["RUNNING"], fields={"error": None})
                    store.finish_assignment(con, sub["id"], "completed")
                    store.add_event(con, task["id"], "subtask_completed",
                                    f"«{sub['title']}»: {(step.result or {}).get('summary', '')}"[:1500],
                                    subtask_id=sub["id"], agent_id=agent.agent_id)
                elif step.status == "in_progress":
                    fields: dict[str, Any] = {"heartbeat_at": now_iso(),
                                              "next_attempt_at": after_seconds(step.next_check_seconds or 0)}
                    if step.external_ref and step.external_ref != sub.get("external_ref"):
                        fields["external_ref"] = step.external_ref
                    store.update_subtask(con, sub["id"], **fields)
                elif step.status == "waiting_approval":
                    approval = step.approval or {}
                    approval_id = new_id("apr")
                    store.add_result(con, task["id"], sub["id"], agent.agent_id, "subtask", step.result or {})
                    store.create_approval(con, {"id": approval_id, "task_id": task["id"], "subtask_id": sub["id"],
                                                "kind": approval.get("kind", "action"),
                                                "title": approval.get("title", "Требуется подтверждение"),
                                                "details": approval.get("details", {}),
                                                "requested_by": agent.agent_id})
                    transition_subtask(con, sub["id"], "WAITING_APPROVAL", reason="Нужно решение человека",
                                       actor=agent.agent_id, expect=["RUNNING"], fields={"approval_id": approval_id})
                    store.finish_assignment(con, sub["id"], "waiting_approval")
                    store.add_event(con, task["id"], "approval_requested", approval.get("title", ""),
                                    {"approval_id": approval_id}, subtask_id=sub["id"], agent_id=agent.agent_id)
                elif step.status in ("blocked", "failed"):
                    if step.result is not None:
                        store.add_result(con, task["id"], sub["id"], agent.agent_id, "subtask", step.result)
                    target = "BLOCKED" if step.status == "blocked" else "FAILED"
                    message = step.error or (step.result or {}).get("summary", "") or target
                    transition_subtask(con, sub["id"], target, reason=message, actor=agent.agent_id,
                                       expect=["RUNNING"], fields={"error": message})
                    store.finish_assignment(con, sub["id"], step.status, message)
                    store.add_event(con, task["id"], f"subtask_{step.status}", message, subtask_id=sub["id"],
                                    agent_id=agent.agent_id, level="warning" if target == "BLOCKED" else "error")
                else:
                    raise NonRetryableError(f"Неизвестный статус шага {step.status}")
        except InvalidTransition as exc:
            store.add_event(None, task["id"], "result_discarded", str(exc), subtask_id=sub["id"],
                            agent_id=agent.agent_id)

    def _update_task_status(self, task_id: str) -> bool:
        store = self.s.store
        task = store.get_task(task_id)
        if not task or task["status"] not in ("RUNNING", "WAITING_AGENT", "WAITING_APPROVAL"):
            return False
        try:
            with store.tx() as con:
                rows = con.execute("SELECT key, status, depends_on_json FROM subtasks WHERE task_id=?",
                                   (task_id,)).fetchall()
                statuses = [r["status"] for r in rows]
                by_key = {r["key"]: r["status"] for r in rows}
                ready_pending = any(r["status"] == "PENDING" and all(by_key.get(k) == "COMPLETED"
                                                                     for k in loads(r["depends_on_json"], []))
                                    for r in rows)
                if statuses and all(s == "COMPLETED" for s in statuses):
                    transition_task(con, task_id, "VERIFYING", reason="Все этапы выполнены", expect=[task["status"]])
                    return True
                if ready_pending or any(s in ("QUEUED", "RUNNING", "WAITING_AGENT", "WAITING_APPROVAL")
                                        for s in statuses):
                    if ready_pending or any(s in ("QUEUED", "RUNNING") for s in statuses):
                        target = "RUNNING"
                    elif "WAITING_APPROVAL" in statuses:
                        target = "WAITING_APPROVAL"
                    else:
                        target = "WAITING_AGENT"
                    if target != task["status"]:
                        transition_task(con, task_id, target, reason="Изменилось состояние этапов",
                                        expect=[task["status"]])
                        return True
                    return False
                subtasks = store.subtasks(task_id)
                failed = [f"{s['key']}: {s.get('error') or 'ошибка'}" for s in subtasks if s["status"] == "FAILED"]
                blocked = [f"{s['key']}: {s.get('error') or 'заблокирована'}" for s in subtasks
                           if s["status"] == "BLOCKED"]
                if failed:
                    target, reason = "FAILED", "Этапы завершились ошибкой: " + "; ".join(failed)
                elif blocked:
                    target, reason = "BLOCKED", "Этапы заблокированы: " + "; ".join(blocked)
                else:
                    target, reason = "FAILED", "План не может быть выполнен"
                transition_task(con, task_id, target, reason=reason, expect=[task["status"]],
                                fields={"error": reason[:2000]})
                if target == "FAILED":
                    store.expire_pending_approvals(con, task_id, "Задача завершилась ошибкой")
                store.add_event(con, task_id, f"task_{target.lower()}", reason,
                                level="error" if target == "FAILED" else "warning")
                return True
        except InvalidTransition:
            return False

    # ------------------------------------------------------------------ проверка результата
    def _phase_verify(self, task_id: str) -> None:
        store = self.s.store
        task = store.get_task(task_id)
        if not task or task["status"] != "VERIFYING" or task["cancel_requested"]:
            return
        subtasks = store.subtasks(task_id)
        results: dict[str, dict[str, Any]] = {}
        for sub in subtasks:
            row = store.latest_result(sub["id"], status="completed")
            if row:
                results[sub["id"]] = row
        agent = self.s.registry.get("verification_agent")
        verifier = self.s.executors["verification"]
        try:
            verification = verifier.verify(task, subtasks, results)
            project = self.s.arch.project_names([int(task["project_id"])]).get(int(task["project_id"]), "—")
            author = self.s.arch.user_names([int(task["created_by"])]).get(int(task["created_by"]), "—")
            content = render_final_report(task, subtasks, results, verification, project, author)
            ctx = ToolContext(user_id=int(task["created_by"]), project_id=int(task["project_id"]), task_id=task_id,
                              subtask_id=None, agent=agent)
            saved = self.s.tools.invoke(ctx, "create_report", {"name": "final-report", "kind": "final_report",
                                                               "title": "Итоговый отчёт задачи",
                                                               "content": content})
        except Exception as exc:  # noqa: BLE001
            self._phase_failure(task_id, "VERIFYING", exc)
            return

        artifact = saved.data["artifact"]
        report_summary = next((r["result"].get("summary") for s in reversed(subtasks)
                               if (r := results.get(s["id"])) and s["role"] == "report"), None)
        summary = report_summary or next((results[s["id"]]["result"].get("summary") for s in reversed(subtasks)
                                          if s["id"] in results), "")
        check = evidence("independent_check", "verification_agent",
                         "; ".join(f"{'OK' if c['passed'] else 'FAIL'} {c['name']}" for c in verification["checks"]))
        result = make_result(task_id, "verification_agent",
                             "completed" if verification["verdict"] == "PASS" else "failed",
                             f"Проверка {'пройдена' if verification['verdict'] == 'PASS' else 'не пройдена'}",
                             data=verification, evidence_items=[check, saved.evidence],
                             artifacts=[{"id": artifact["id"], "name": artifact["name"], "kind": artifact["kind"],
                                         "sha256": artifact["sha256"]}])
        try:
            with store.tx() as con:
                store.add_result(con, task_id, None, "verification_agent", "verification", result)
                store.update_task(con, task_id, summary=(summary or "")[:4000], phase_attempts=0,
                                  next_attempt_at=None)
                if verification["verdict"] != "PASS":
                    failed = "; ".join(c["name"] for c in verification["checks"] if not c["passed"])
                    transition_task(con, task_id, "FAILED", reason=f"Проверка не пройдена: {failed}",
                                    actor="verification_agent", expect=["VERIFYING"],
                                    fields={"error": f"Проверка не пройдена: {failed}"})
                    store.add_event(con, task_id, "verification_failed", failed, agent_id="verification_agent",
                                    level="error")
                elif self._result_needs_approval(task):
                    approval_id = new_id("apr")
                    store.create_approval(con, {"id": approval_id, "task_id": task_id, "kind": "result",
                                                "requested_by": "verification_agent",
                                                "title": "Принять результат задачи?",
                                                "details": {"artifact_id": artifact["id"]}})
                    transition_task(con, task_id, "WAITING_APPROVAL", reason="Результат требует утверждения",
                                    actor="verification_agent", expect=["VERIFYING"])
                    store.add_event(con, task_id, "approval_requested", "Результат ожидает утверждения",
                                    {"approval_id": approval_id}, agent_id="verification_agent")
                else:
                    transition_task(con, task_id, "COMPLETED", reason="Проверка пройдена",
                                    actor="verification_agent", expect=["VERIFYING"])
                    store.add_event(con, task_id, "task_completed", "Задача выполнена и проверена",
                                    {"final_report": artifact["id"]}, agent_id="verification_agent")
        except InvalidTransition:
            store.add_event(None, task_id, "result_discarded", "Проверка завершена после отмены задачи",
                            agent_id="verification_agent")

    def _result_needs_approval(self, task: dict[str, Any]) -> bool:
        mode = self.s.settings.result_approval
        if mode == "always":
            return True
        if mode == "never":
            return False
        had_approvals = bool(self.s.store.approvals_for_tasks([task["id"]]))
        return (task.get("analysis") or {}).get("risk_level") == "high" and not had_approvals


__all__ = ["Orchestrator", "SUBTASK_FINAL"]
