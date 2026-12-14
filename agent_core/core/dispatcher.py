"""A4 Dispatcher: назначает только включённых, доступных и разрешённых агентов."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent_core.registry import AgentPassport


@dataclass
class DispatchDecision:
    outcome: str  # assigned | wait | blocked
    agent: AgentPassport | None = None
    reason: str = ""


class Dispatcher:
    def __init__(self, services: Any) -> None:
        self.s = services

    def choose(self, task: dict[str, Any], subtask: dict[str, Any]) -> DispatchDecision:
        role = subtask["role"]
        candidates = [a for a in self.s.registry.all() if a.role == role and a.dispatchable]
        if not candidates:
            return DispatchDecision("blocked", reason=f"Нет агента с ролью {role}")
        enabled = [a for a in candidates if a.enabled]
        if not enabled:
            return DispatchDecision("blocked", reason=f"Все агенты роли {role} отключены администратором")

        project_role = self.s.arch.project_role(int(task["created_by"]), int(task["project_id"]))
        if project_role is None:
            return DispatchDecision("blocked", reason="Автор задачи больше не имеет доступа к проекту")
        permitted = [a for a in enabled if project_role in a.allowed_project_roles]
        if not permitted:
            need = sorted({r for a in enabled for r in a.allowed_project_roles})
            return DispatchDecision("blocked", reason=f"Недостаточно прав автора задачи: нужна роль в проекте "
                                                      f"{', '.join(need)}, а у автора — {project_role}")

        # Подзадача, уже начатая конкретным агентом (DEV TEAM, подтверждения), остаётся за ним.
        sticky = subtask.get("agent_id") if subtask.get("external_ref") or subtask.get("approval_id") else None
        if sticky:
            permitted = [a for a in permitted if a.agent_id == sticky] or permitted

        available: list[AgentPassport] = []
        reasons: list[str] = []
        permanent: list[str] = []
        for agent in permitted:
            executor = self.s.executors.get(agent.executor)
            if executor is None:
                permanent.append(f"{agent.agent_id}: нет исполнителя {agent.executor}")
                continue
            ok, reason, is_permanent = executor.available(agent, task)
            if ok:
                available.append(agent)
            elif is_permanent:
                permanent.append(reason)
            else:
                reasons.append(reason)
        if not available:
            if reasons:
                return DispatchDecision("wait", reason="; ".join(sorted(set(reasons))))
            return DispatchDecision("blocked", reason="; ".join(sorted(set(permanent))) or "Агент недоступен")

        load = self.s.store.running_by_agent()
        free = [a for a in available if load.get(a.agent_id, 0) < a.max_concurrent]
        if not free:
            return DispatchDecision("wait", reason="Все подходящие агенты заняты")
        free.sort(key=lambda a: (load.get(a.agent_id, 0), a.agent_id))
        return DispatchDecision("assigned", agent=free[0])
