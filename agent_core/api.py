"""HTTP API Agent Core внутри ARCH: /api/agent-core/*. Используется та же cookie-сессия ARCH."""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from agent_core.service import AgentCoreService, ServiceError


class TaskCreateBody(BaseModel):
    project_id: int
    request: str = Field(min_length=10, max_length=8000)
    title: str | None = Field(default=None, max_length=160)
    priority: int = Field(default=5, ge=1, le=9)


class ReasonBody(BaseModel):
    reason: str | None = Field(default=None, max_length=2000)


class DecisionBody(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    reason: str | None = Field(default=None, max_length=2000)


class AgentToggleBody(BaseModel):
    enabled: bool


class DevTeamLinkBody(BaseModel):
    devteam_project_id: str | None = Field(default=None, max_length=64)


def create_agent_core_router(current_user_dep: Callable[..., dict[str, Any]]) -> APIRouter:
    router = APIRouter(prefix="/api/agent-core", tags=["Agent Core"])

    def service(request: Request) -> AgentCoreService:
        runtime = getattr(request.app.state, "agent_core_runtime", None)
        if runtime is None:
            raise HTTPException(503, "Agent Core не запущен. Проверьте журнал ARCH и настройки ARCH_AGENT_*")
        return runtime.service

    def call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ServiceError as exc:
            raise HTTPException(exc.status_code, str(exc)) from None

    @router.get("/status")
    def status(svc: AgentCoreService = Depends(service), user=Depends(current_user_dep)):
        return call(svc.status, user)

    @router.get("/agents")
    def agents(svc: AgentCoreService = Depends(service), user=Depends(current_user_dep)):
        return call(svc.list_agents, user)

    @router.patch("/agents/{agent_id}")
    def toggle_agent(agent_id: str, body: AgentToggleBody, svc: AgentCoreService = Depends(service),
                     user=Depends(current_user_dep)):
        return call(svc.set_agent_enabled, user, agent_id, body.enabled)

    @router.get("/tasks")
    def list_tasks(project_id: int | None = None, limit: int = 50, svc: AgentCoreService = Depends(service),
                   user=Depends(current_user_dep)):
        return call(svc.list_tasks, user, project_id, limit)

    @router.post("/tasks", status_code=201)
    def create_task(body: TaskCreateBody, svc: AgentCoreService = Depends(service), user=Depends(current_user_dep)):
        return call(svc.create_task, user, body.project_id, body.request, body.title, body.priority)

    @router.get("/tasks/{task_id}")
    def get_task(task_id: str, svc: AgentCoreService = Depends(service), user=Depends(current_user_dep)):
        return call(svc.get_task, user, task_id)

    @router.get("/tasks/{task_id}/events")
    def task_events(task_id: str, after: int = 0, svc: AgentCoreService = Depends(service),
                    user=Depends(current_user_dep)):
        return call(svc.task_events, user, task_id, after)

    @router.post("/tasks/{task_id}/cancel")
    def cancel_task(task_id: str, body: ReasonBody | None = None, svc: AgentCoreService = Depends(service),
                    user=Depends(current_user_dep)):
        return call(svc.cancel_task, user, task_id, body.reason if body else None)

    @router.post("/tasks/{task_id}/retry")
    def retry_task(task_id: str, svc: AgentCoreService = Depends(service), user=Depends(current_user_dep)):
        return call(svc.retry_task, user, task_id)

    @router.get("/tasks/{task_id}/artifacts/{artifact_id}")
    def artifact(task_id: str, artifact_id: str, svc: AgentCoreService = Depends(service),
                 user=Depends(current_user_dep)):
        path, filename = call(svc.artifact_file, user, task_id, artifact_id)
        return FileResponse(path, filename=filename, media_type="text/markdown; charset=utf-8")

    @router.get("/approvals")
    def approvals(status: str | None = "PENDING", svc: AgentCoreService = Depends(service),
                  user=Depends(current_user_dep)):
        return call(svc.list_approvals, user, status if status in ("PENDING", "APPROVED", "REJECTED", "EXPIRED") else None)

    @router.post("/approvals/{approval_id}/decision")
    def decide(approval_id: str, body: DecisionBody, svc: AgentCoreService = Depends(service),
               user=Depends(current_user_dep)):
        return call(svc.decide_approval, user, approval_id, body.decision, body.reason)

    @router.get("/projects/{project_id}/devteam")
    def devteam_info(project_id: int, svc: AgentCoreService = Depends(service), user=Depends(current_user_dep)):
        return call(svc.devteam_info, user, project_id)

    @router.get("/projects/{project_id}/devteam/projects")
    def devteam_projects(project_id: int, svc: AgentCoreService = Depends(service), user=Depends(current_user_dep)):
        return call(svc.devteam_projects, user, project_id)

    @router.put("/projects/{project_id}/devteam")
    def link_devteam(project_id: int, body: DevTeamLinkBody, svc: AgentCoreService = Depends(service),
                     user=Depends(current_user_dep)):
        return call(svc.link_devteam, user, project_id, body.devteam_project_id)

    return router
