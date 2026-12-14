"""Операции Agent Core для интерфейса и API. Здесь — все проверки прав пользователя.

Правила (как в ARCH): проект виден владельцу и участникам; чужой проект — «не найден» (404).
  • поставить задачу — любой участник проекта;
  • отменить / повторить — автор задачи, владелец проекта или администратор-участник;
  • утвердить план или результат — автор, владелец проекта или администратор-участник;
  • применить или отклонить изменения кода (patch) — только владелец проекта или администратор-участник;
  • связать проект с DEV TEAM — владелец проекта или администратор-участник;
  • включить или отключить агента — только администратор ARCH.
"""
from __future__ import annotations

from typing import Any

from agent_core.state import (STATUS_LABELS_RU, SUBTASK_FINAL, TASK_FINAL, InvalidTransition, record_task_created,
                              transition_subtask, transition_task)
from agent_core.tools import artifact_path
from agent_core.util import new_id, truncate


class ServiceError(RuntimeError):
    status_code = 400


class NotFound(ServiceError):
    status_code = 404


class Forbidden(ServiceError):
    status_code = 403


class Conflict(ServiceError):
    status_code = 409


class BadRequest(ServiceError):
    status_code = 400


class AgentCoreService:
    def __init__(self, runtime: Any) -> None:
        self.rt = runtime
        self.store = runtime.store
        self.arch = runtime.arch

    # ------------------------------------------------------------------ права
    def _role(self, user: dict[str, Any], project_id: int) -> str:
        role = self.arch.project_role(int(user["id"]), int(project_id))
        if role is None:
            raise NotFound("Проект не найден")
        return role

    def _task(self, user: dict[str, Any], task_id: str) -> tuple[dict[str, Any], str]:
        task = self.store.get_task(task_id)
        if not task:
            raise NotFound("Задача не найдена")
        role = self.arch.project_role(int(user["id"]), int(task["project_id"]))
        if role is None:
            raise NotFound("Задача не найдена")
        return task, role

    @staticmethod
    def _is_admin(user: dict[str, Any]) -> bool:
        return user.get("role") == "admin"

    def _can_manage(self, user: dict[str, Any], task: dict[str, Any], role: str) -> bool:
        return int(task["created_by"]) == int(user["id"]) or role == "owner" or self._is_admin(user)

    def _can_decide(self, user: dict[str, Any], task: dict[str, Any], role: str, kind: str) -> bool:
        if kind in ("plan", "result"):
            return self._can_manage(user, task, role)
        return role == "owner" or self._is_admin(user)

    # ------------------------------------------------------------------ задачи
    def create_task(self, user: dict[str, Any], project_id: int, request: str, title: str | None = None,
                    priority: int = 5) -> dict[str, Any]:
        self._role(user, project_id)
        request = (request or "").strip()
        if not 10 <= len(request) <= 8000:
            raise BadRequest("Опишите задачу: от 10 до 8000 символов")
        if not 1 <= int(priority) <= 9:
            raise BadRequest("Приоритет — от 1 (высший) до 9")
        title = (title or "").strip() or truncate(" ".join(request.split()), 90, "…")
        task_id = new_id("task")
        with self.store.tx() as con:
            self.store.insert_task(con, {"id": task_id, "project_id": int(project_id), "created_by": int(user["id"]),
                                         "title": title[:160], "request": request, "priority": int(priority),
                                         "status": "CREATED"})
            record_task_created(con, task_id, f"user:{user['id']}")
            self.store.add_event(con, task_id, "task_created", f"Задача поставлена: {title[:160]}",
                                 {"priority": int(priority)})
        self.rt.wake()
        return self.get_task(user, task_id)

    def list_tasks(self, user: dict[str, Any], project_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        projects = self.arch.user_project_ids(int(user["id"]))
        if project_id is not None:
            if int(project_id) not in projects:
                raise NotFound("Проект не найден")
            projects = [int(project_id)]
        tasks = self.store.list_tasks(projects, min(max(1, limit), 200))
        names = self.arch.project_names(sorted({t["project_id"] for t in tasks}))
        authors = self.arch.user_names(sorted({t["created_by"] for t in tasks}))
        pending = {a["task_id"] for a in self.store.approvals_for_tasks([t["id"] for t in tasks], status="PENDING")}
        for task in tasks:
            task["project_name"] = names.get(task["project_id"], "—")
            task["author"] = authors.get(task["created_by"], "—")
            task["status_label"] = STATUS_LABELS_RU.get(task["status"], task["status"])
            task["pending_approval"] = task["id"] in pending
        return tasks

    def get_task(self, user: dict[str, Any], task_id: str) -> dict[str, Any]:
        task, role = self._task(user, task_id)
        subtasks = self.store.subtasks(task_id)
        results = self.store.results(task_id)
        approvals = self.store.approvals_for_tasks([task_id])
        for approval in approvals:
            approval["can_decide"] = approval["status"] == "PENDING" and self._can_decide(user, task, role,
                                                                                          approval["kind"])
        latest: dict[str, dict[str, Any]] = {}
        for row in results:
            if row.get("subtask_id"):
                latest[row["subtask_id"]] = row
        for sub in subtasks:
            row = latest.get(sub["id"])
            payload = (row or {}).get("result") or {}
            data = dict(payload.get("data") or {})
            if "documents" in data:  # полный текст документов в интерфейс не отдаём
                data["documents"] = [{k: d.get(k) for k in ("name", "chars", "truncated", "error")}
                                     for d in data["documents"]]
            sub["status_label"] = STATUS_LABELS_RU.get(sub["status"], sub["status"])
            sub["result"] = {k: payload.get(k) for k in ("status", "summary", "evidence", "warnings", "errors",
                                                         "artifacts", "requires_approval")} if payload else None
            if sub["result"] is not None:
                sub["result"]["data"] = data
        phase_results = [{"phase": r["phase"], "agent_id": r["agent_id"], "status": r["status"],
                          "summary": r["summary"], "created_at": r["created_at"],
                          "evidence": (r.get("result") or {}).get("evidence", []),
                          "data": (r.get("result") or {}).get("data", {}) if r["phase"] == "verification" else None}
                         for r in results if r["phase"] in ("analysis", "plan", "verification")]
        names = self.arch.project_names([int(task["project_id"])])
        authors = self.arch.user_names([int(task["created_by"])])
        return {
            **task,
            "status_label": STATUS_LABELS_RU.get(task["status"], task["status"]),
            "project_name": names.get(int(task["project_id"]), "—"),
            "author": authors.get(int(task["created_by"]), "—"),
            "my_project_role": role,
            "can_manage": self._can_manage(user, task, role),
            "subtasks": subtasks,
            "phases": phase_results,
            "approvals": approvals,
            "artifacts": self.store.artifacts(task_id),
            "transitions": self.store.transitions(task_id),
            "events": self.store.events(task_id, 0, 80),
        }

    def task_events(self, user: dict[str, Any], task_id: str, after_id: int = 0) -> list[dict[str, Any]]:
        self._task(user, task_id)
        return self.store.events(task_id, int(after_id), 200)

    def cancel_task(self, user: dict[str, Any], task_id: str, reason: str | None = None) -> dict[str, Any]:
        task, role = self._task(user, task_id)
        if not self._can_manage(user, task, role):
            raise Forbidden("Отменить задачу может автор, владелец проекта или администратор")
        if task["status"] in TASK_FINAL:
            raise Conflict("Задача уже завершена")
        message = f"Отменена пользователем {user.get('display_name') or user['id']}" + (f": {reason}" if reason else "")
        warnings: list[str] = []
        try:
            with self.store.tx() as con:
                con.execute("UPDATE tasks SET cancel_requested=1 WHERE id=?", (task_id,))
                transition_task(con, task_id, "CANCELLED", reason=message, actor=f"user:{user['id']}")
                for sub in self.store.subtasks(task_id):
                    if sub["status"] not in SUBTASK_FINAL:
                        transition_subtask(con, sub["id"], "CANCELLED", reason=message, actor=f"user:{user['id']}")
                        if sub.get("external_ref") and sub["status"] == "RUNNING":
                            warnings.append(f"Запуск DEV TEAM {sub['external_ref']} продолжит работу в DEV TEAM; "
                                            f"patch не будет применён без подтверждения.")
                self.store.expire_pending_approvals(con, task_id, "Задача отменена")
                self.store.add_event(con, task_id, "task_cancelled", message, {"warnings": warnings},
                                     level="warning")
        except InvalidTransition as exc:
            raise Conflict(str(exc)) from exc
        self.rt.wake()
        return {"task_id": task_id, "status": "CANCELLED", "warnings": warnings}

    def retry_task(self, user: dict[str, Any], task_id: str) -> dict[str, Any]:
        task, role = self._task(user, task_id)
        if not self._can_manage(user, task, role):
            raise Forbidden("Повторить задачу может автор, владелец проекта или администратор")
        if task["status"] not in ("FAILED", "BLOCKED"):
            raise Conflict("Повторить можно только задачу со статусом «Ошибка» или «Заблокирована»")
        subtasks = self.store.subtasks(task_id)
        actor = f"user:{user['id']}"
        try:
            with self.store.tx() as con:
                if not task.get("plan") or not subtasks:
                    transition_task(con, task_id, "CREATED", reason="Повтор с анализа", actor=actor,
                                    fields={"error": None, "phase_attempts": 0, "next_attempt_at": None})
                else:
                    by_key = {s["key"]: s for s in subtasks}
                    for sub in subtasks:
                        if sub["status"] in ("FAILED", "BLOCKED", "SKIPPED"):
                            deps_ok = all(by_key[k]["status"] == "COMPLETED" for k in sub["depends_on"] if k in by_key)
                            transition_subtask(con, sub["id"], "QUEUED" if deps_ok else "PENDING", reason="Повтор",
                                               actor=actor, fields={"error": None, "attempt": 0,
                                                                    "external_ref": None, "approval_id": None,
                                                                    "next_attempt_at": None, "waiting_since": None})
                    transition_task(con, task_id, "QUEUED", reason="Повтор незавершённых этапов", actor=actor,
                                    fields={"error": None, "phase_attempts": 0, "next_attempt_at": None})
                self.store.add_event(con, task_id, "task_retry", "Задача поставлена на повтор")
        except InvalidTransition as exc:
            raise Conflict(str(exc)) from exc
        self.rt.wake()
        return self.get_task(user, task_id)

    # ------------------------------------------------------------------ подтверждения
    def list_approvals(self, user: dict[str, Any], status: str | None = "PENDING") -> list[dict[str, Any]]:
        projects = self.arch.user_project_ids(int(user["id"]))
        tasks = {t["id"]: t for t in self.store.list_tasks(projects, 500)}
        approvals = self.store.approvals_for_tasks(list(tasks), status=status)
        names = self.arch.project_names(sorted({t["project_id"] for t in tasks.values()}))
        for approval in approvals:
            task = tasks[approval["task_id"]]
            role = self.arch.project_role(int(user["id"]), int(task["project_id"])) or "member"
            approval["task_title"] = task["title"]
            approval["project_name"] = names.get(task["project_id"], "—")
            approval["can_decide"] = approval["status"] == "PENDING" and self._can_decide(user, task, role,
                                                                                          approval["kind"])
        return approvals

    def decide_approval(self, user: dict[str, Any], approval_id: str, decision: str,
                        reason: str | None = None) -> dict[str, Any]:
        approval = self.store.get_approval(approval_id)
        if not approval:
            raise NotFound("Запрос на подтверждение не найден")
        task, role = self._task(user, approval["task_id"])
        if decision not in ("approve", "reject"):
            raise BadRequest("Решение: approve или reject")
        if not self._can_decide(user, task, role, approval["kind"]):
            raise Forbidden("Это решение может принять только владелец проекта или администратор"
                            if approval["kind"] not in ("plan", "result")
                            else "Это решение может принять автор задачи, владелец проекта или администратор")
        status = "APPROVED" if decision == "approve" else "REJECTED"
        actor = f"user:{user['id']}"
        reason = (reason or "").strip()[:2000] or None
        try:
            with self.store.tx() as con:
                if not self.store.decide_approval(con, approval_id, status, int(user["id"]), reason):
                    raise Conflict("Решение по этому запросу уже принято")
                label = "подтвердил" if status == "APPROVED" else "отклонил"
                self.store.add_event(con, task["id"], "approval_decided",
                                     f"{user.get('display_name') or user['id']} {label}: {approval['title']}",
                                     {"approval_id": approval_id, "reason": reason}, subtask_id=approval.get("subtask_id"))
                kind = approval["kind"]
                if kind == "plan":
                    if status == "APPROVED":
                        transition_task(con, task["id"], "QUEUED", reason="План утверждён", actor=actor,
                                        expect=["WAITING_APPROVAL"])
                    else:
                        con.execute("UPDATE tasks SET cancel_requested=1 WHERE id=?", (task["id"],))
                        transition_task(con, task["id"], "CANCELLED", reason="План отклонён", actor=actor,
                                        expect=["WAITING_APPROVAL"])
                        for sub in self.store.subtasks(task["id"]):
                            if sub["status"] not in SUBTASK_FINAL:
                                transition_subtask(con, sub["id"], "CANCELLED", reason="План отклонён", actor=actor)
                elif kind == "result":
                    if status == "APPROVED":
                        transition_task(con, task["id"], "COMPLETED", reason="Результат утверждён", actor=actor,
                                        expect=["WAITING_APPROVAL"])
                    else:
                        transition_task(con, task["id"], "BLOCKED", reason=f"Результат отклонён: {reason or ''}",
                                        actor=actor, expect=["WAITING_APPROVAL"],
                                        fields={"error": f"Результат отклонён пользователем. {reason or ''}".strip()})
                else:
                    sub_id = approval.get("subtask_id")
                    if not sub_id:
                        raise Conflict("Запрос не связан с этапом")
                    transition_subtask(con, sub_id, "QUEUED", reason=f"Решение человека: {status}", actor=actor,
                                       expect=["WAITING_APPROVAL"], fields={"next_attempt_at": None})
        except InvalidTransition as exc:
            raise Conflict(f"Состояние задачи изменилось: {exc}") from exc
        self.rt.wake()
        return {"approval_id": approval_id, "status": status}

    # ------------------------------------------------------------------ агенты
    def list_agents(self, user: dict[str, Any]) -> list[dict[str, Any]]:
        states = self.rt.monitor.agent_states()
        visible = set(self.arch.user_project_ids(int(user["id"])))
        visible_tasks = {t["id"] for t in self.store.list_tasks(sorted(visible), 500)} if visible else set()
        items = []
        for agent in self.rt.registry.all():
            state = states.get(agent.agent_id, {})
            running = state.get("running_tasks", [])
            items.append({
                "agent_id": agent.agent_id, "name": agent.name, "role": agent.role, "group": agent.group,
                "description": agent.description, "executor": agent.executor,
                "model": agent.model or (self.rt.llm.model if agent.executor in ("llm", "report") or
                                         agent.agent_id in ("task_analyst", "planner") else None),
                "tools": agent.tools, "permissions": agent.permissions, "timeout": agent.timeout,
                "max_retries": agent.max_retries, "version": agent.version, "enabled": agent.enabled,
                "core": agent.core, "planner_visible": agent.planner_visible,
                "allowed_project_roles": agent.allowed_project_roles,
                "state": state.get("state", "IDLE"), "note": state.get("note", ""),
                "current_tasks": [t for t in running if t in visible_tasks],
                "hidden_tasks": len([t for t in running if t not in visible_tasks]),
                "assignments_24h": state.get("assignments_24h", 0), "errors_24h": state.get("errors_24h", 0),
                "recent_results": [r for r in state.get("recent_results", []) if r["task_id"] in visible_tasks],
            })
        return items

    def set_agent_enabled(self, user: dict[str, Any], agent_id: str, enabled: bool) -> dict[str, Any]:
        if not self._is_admin(user):
            raise Forbidden("Включать и отключать агентов может только администратор")
        agent = self.rt.registry.get(agent_id)
        if agent is None:
            raise NotFound("Агент не найден")
        if agent.core and not enabled:
            raise Conflict("Агентов управляющего ядра отключать нельзя")
        self.rt.registry.set_enabled(agent_id, bool(enabled))
        self.store.add_event(None, None, "agent_toggled",
                             f"{user.get('display_name') or user['id']} {'включил' if enabled else 'отключил'} "
                             f"агента {agent_id}", {"agent_id": agent_id, "enabled": bool(enabled)})
        self.rt.wake()
        return {"agent_id": agent_id, "enabled": bool(enabled)}

    # ------------------------------------------------------------------ артефакты
    def artifact_file(self, user: dict[str, Any], task_id: str, artifact_id: str) -> tuple[Any, str]:
        self._task(user, task_id)
        artifact = self.store.get_artifact(artifact_id)
        if not artifact or artifact["task_id"] != task_id:
            raise NotFound("Артефакт не найден")
        path = artifact_path(self.rt.settings, artifact)
        if not path.is_file():
            raise NotFound("Файл артефакта отсутствует")
        return path, f"{artifact['name'][:80]}.md".replace("/", "_").replace("\\", "_")

    # ------------------------------------------------------------------ DEV TEAM
    def devteam_info(self, user: dict[str, Any], project_id: int) -> dict[str, Any]:
        role = self._role(user, project_id)
        link = self.store.devteam_link(int(project_id))
        try:
            self.rt.devteam_factory()
            configured = True
        except Exception:  # noqa: BLE001
            configured = False
        return {"configured": configured, "link": link,
                "can_link": configured and (role == "owner" or self._is_admin(user))}

    def devteam_projects(self, user: dict[str, Any], project_id: int) -> list[dict[str, Any]]:
        role = self._role(user, project_id)
        if not (role == "owner" or self._is_admin(user)):
            raise Forbidden("Связывать проект с DEV TEAM может владелец проекта или администратор")
        try:
            adapter = self.rt.devteam_factory()
            projects = adapter.list_projects()
        except Exception as exc:  # noqa: BLE001
            raise Conflict(f"DEV TEAM недоступен: {exc}") from exc
        linked = {r["devteam_project_id"]: r["arch_project_id"]
                  for r in self.store.query("SELECT * FROM devteam_links")}
        return [{"id": p.get("id"), "name": p.get("name"), "test_profile": p.get("test_profile"),
                 "linked_to": linked.get(p.get("id"))} for p in projects]

    def link_devteam(self, user: dict[str, Any], project_id: int, devteam_project_id: str | None) -> dict[str, Any]:
        role = self._role(user, project_id)
        if not (role == "owner" or self._is_admin(user)):
            raise Forbidden("Связывать проект с DEV TEAM может владелец проекта или администратор")
        if not devteam_project_id:
            self.store.delete_devteam_link(int(project_id))
            return {"link": None}
        projects = {p["id"]: p for p in self.devteam_projects(user, project_id)}
        target = projects.get(devteam_project_id)
        if not target:
            raise NotFound("Проект DEV TEAM не найден")
        if target["linked_to"] not in (None, int(project_id)):
            raise Conflict("Этот проект DEV TEAM уже связан с другим проектом ARCH")
        self.store.set_devteam_link(int(project_id), devteam_project_id, target.get("name"), int(user["id"]))
        self.store.add_event(None, None, "devteam_linked",
                             f"Проект ARCH #{project_id} связан с DEV TEAM {target.get('name')}",
                             {"project_id": int(project_id), "devteam_project_id": devteam_project_id})
        return {"link": self.store.devteam_link(int(project_id))}

    # ------------------------------------------------------------------ сводка
    def status(self, user: dict[str, Any]) -> dict[str, Any]:
        projects = self.arch.user_project_ids(int(user["id"]))
        tasks = self.store.list_tasks(projects, 500)
        counts: dict[str, int] = {}
        for task in tasks:
            counts[task["status"]] = counts.get(task["status"], 0) + 1
        pending = self.store.approvals_for_tasks([t["id"] for t in tasks], status="PENDING")
        status = self.rt.status()
        if not self._is_admin(user):
            status.pop("settings", None)
        return {**status, "task_counts": counts, "pending_approvals": len(pending)}
