"""Tool Gateway (раздел 7 ТЗ): агенты выполняют действия только через разрешённые инструменты.

Каждый вызов проходит проверки:
  1) инструмент существует;
  2) инструмент есть в паспорте агента (tools);
  3) у агента есть нужное разрешение (permissions);
  4) автор задачи сейчас имеет доступ к проекту (проверка в базе ARCH при каждом вызове)
     и его роль в проекте разрешена паспортом агента;
  5) для рискованных операций есть решение человека, привязанное к этой задаче,
     подзадаче, инструменту и объекту;
  6) параметры соответствуют схеме;
  7) соблюдается тайм-аут.
Каждый вызов, в том числе отклонённый, записывается в журнал tool_calls.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agent_core.registry import AgentPassport
from agent_core.results import detect_injection, evidence
from agent_core.schema import validate
from agent_core.util import new_id, redactor


class ToolError(RuntimeError):
    retryable = False


class ToolNotFound(ToolError):
    pass


class ToolPermissionDenied(ToolError):
    pass


class ApprovalRequired(ToolError):
    pass


class ToolParamsInvalid(ToolError):
    pass


class ToolTimeout(ToolError):
    retryable = True


@dataclass
class ToolContext:
    user_id: int
    project_id: int
    task_id: str
    subtask_id: str | None
    agent: AgentPassport
    approval_id: str | None = None


@dataclass
class ToolSpec:
    name: str
    description: str
    permission: str | None
    risk: str  # read | write | external | risky
    timeout: float
    params_schema: dict[str, Any]
    handler: Callable[["ToolGateway", ToolContext, dict[str, Any]], dict[str, Any]]
    requires_approval: str | None = None  # None | "APPROVED" | "REJECTED"


@dataclass
class ToolResult:
    tool: str
    call_id: int
    data: dict[str, Any]
    evidence: dict[str, Any]


class ToolGateway:
    def __init__(self, store: Any, arch: Any, settings: Any,
                 devteam_factory: Callable[[], Any] | None = None) -> None:
        self.store = store
        self.arch = arch
        self.settings = settings
        self.devteam_factory = devteam_factory
        self._tools: dict[str, ToolSpec] = {}
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="agent-tool")
        for spec in builtin_tools():
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"Инструмент {spec.name} уже зарегистрирован")
        self._tools[spec.name] = spec

    def specs(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def devteam(self) -> Any:
        if self.devteam_factory is None:
            from agent_core.devteam import DevTeamNotConfigured
            raise DevTeamNotConfigured("Интеграция с DEV TEAM не настроена")
        return self.devteam_factory()

    # ------------------------------------------------------------------ вызов
    def invoke(self, ctx: ToolContext, name: str, params: dict[str, Any] | None = None) -> ToolResult:
        params = dict(params or {})
        base = {"task_id": ctx.task_id, "subtask_id": ctx.subtask_id, "agent_id": ctx.agent.agent_id,
                "user_id": ctx.user_id, "project_id": ctx.project_id, "tool": name, "params": params}

        def deny(exc_cls: type[ToolError], message: str) -> None:
            call_id = self.store.start_tool_call({**base, "status": "denied"})
            self.store.finish_tool_call(call_id, "denied", 0, message)
            self.store.add_event(None, ctx.task_id, "tool_denied", message,
                                 {"tool": name, "call_id": call_id}, subtask_id=ctx.subtask_id,
                                 agent_id=ctx.agent.agent_id, level="security")
            raise exc_cls(message)

        spec = self._tools.get(name)
        if spec is None:
            deny(ToolNotFound, f"Инструмент {name} не существует")
        assert spec is not None
        if name not in ctx.agent.tools:
            deny(ToolPermissionDenied, f"Агенту {ctx.agent.agent_id} не разрешён инструмент {name}")
        if spec.permission and spec.permission not in ctx.agent.permissions:
            deny(ToolPermissionDenied, f"У агента {ctx.agent.agent_id} нет разрешения {spec.permission}")
        role = self.arch.project_role(ctx.user_id, ctx.project_id)
        if role is None:
            deny(ToolPermissionDenied, "У автора задачи нет доступа к проекту")
        if role not in ctx.agent.allowed_project_roles:
            deny(ToolPermissionDenied, f"Роль автора в проекте ({role}) не позволяет агенту {ctx.agent.agent_id} "
                                       f"выполнять это действие")
        errors = validate(params, spec.params_schema)
        if errors:
            deny(ToolParamsInvalid, "Недопустимые параметры: " + "; ".join(errors[:5]))
        if spec.requires_approval:
            problem = self._approval_problem(ctx, spec, params)
            if problem:
                deny(ApprovalRequired, problem)

        call_id = self.store.start_tool_call({**base, "status": "running"})
        started = time.monotonic()
        future = self._pool.submit(spec.handler, self, ctx, params)
        try:
            data = future.result(timeout=spec.timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            self.store.finish_tool_call(call_id, "timeout", int((time.monotonic() - started) * 1000),
                                        f"Тайм-аут {spec.timeout} с")
            raise ToolTimeout(f"Инструмент {name} не уложился в {spec.timeout} с") from None
        except Exception as exc:
            self.store.finish_tool_call(call_id, "error", int((time.monotonic() - started) * 1000),
                                        f"{type(exc).__name__}: {exc}")
            raise
        self.store.finish_tool_call(call_id, "ok", int((time.monotonic() - started) * 1000))
        return ToolResult(tool=name, call_id=call_id, data=data,
                          evidence=evidence("tool_result", name, spec.description, ref=f"tool_call:{call_id}"))

    def _approval_problem(self, ctx: ToolContext, spec: ToolSpec, params: dict[str, Any]) -> str | None:
        if not ctx.approval_id:
            return f"Операция {spec.name} требует подтверждения человека"
        approval = self.store.get_approval(ctx.approval_id)
        if not approval:
            return "Подтверждение не найдено"
        if approval["task_id"] != ctx.task_id or approval.get("subtask_id") != ctx.subtask_id:
            return "Подтверждение относится к другой задаче"
        if approval["status"] != spec.requires_approval:
            return f"Для {spec.name} нужно решение {spec.requires_approval}, а получено {approval['status']}"
        details = approval.get("details") or {}
        allowed_tool = details.get("tool") if spec.requires_approval == "APPROVED" else details.get("on_reject_tool")
        if allowed_tool != spec.name:
            return f"Подтверждение выдано не для инструмента {spec.name}"
        for key, value in (details.get("bind") or {}).items():
            if params.get(key) != value:
                return f"Подтверждение выдано для другого объекта ({key})"
        return None


# ====================================================================== встроенные инструменты
def _read_project_metadata(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    metadata = gw.arch.project_metadata(ctx.project_id)
    if metadata is None:
        raise ToolError("Проект не найден")
    return {"project": metadata}


def _read_project_documents(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    settings = gw.settings
    limit = min(int(params.get("max_files", settings.max_documents)), settings.max_documents)
    files = gw.arch.project_files(ctx.project_id)
    remaining = settings.max_documents_total_chars
    documents: list[dict[str, Any]] = []
    for file_row in files[:limit]:
        if remaining <= 0:
            documents.append({"name": file_row["name"], "chars": 0, "text": "", "truncated": True,
                              "error": "превышен общий лимит текста документов"})
            continue
        doc = gw.arch.read_file_text(file_row, min(settings.max_document_chars, remaining))
        doc["injection_suspected"] = detect_injection(doc.get("text", ""))
        remaining -= len(doc.get("text", ""))
        documents.append(doc)
    return {"documents": documents, "files_total": len(files), "files_skipped": max(0, len(files) - limit)}


_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,59}$")


def _create_report(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    name = params["name"]
    content = redactor.text(params["content"])
    artifact_id = new_id("art")
    task_dir = (gw.settings.artifacts_dir / ctx.task_id).resolve()
    task_dir.mkdir(parents=True, exist_ok=True)
    path = (task_dir / f"{name}-{artifact_id[-6:]}.md").resolve()
    if task_dir not in path.parents:
        raise ToolPermissionDenied("Путь отчёта вне каталога задачи")
    raw = content.encode("utf-8")
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    rel_path = path.relative_to(gw.settings.artifacts_dir.resolve()).as_posix()
    artifact = {"id": artifact_id, "task_id": ctx.task_id, "subtask_id": ctx.subtask_id,
                "agent_id": ctx.agent.agent_id, "kind": params.get("kind", "report"),
                "name": params.get("title") or name, "rel_path": rel_path, "size": len(raw), "sha256": digest}
    with gw.store.tx() as con:
        gw.store.add_artifact(con, artifact)
    return {"artifact": artifact}


def _linked_devteam_project(gw: ToolGateway, ctx: ToolContext) -> str:
    link = gw.store.devteam_link(ctx.project_id)
    if not link:
        raise ToolError("Проект ARCH не связан с проектом DEV TEAM")
    return link["devteam_project_id"]


def _owned_run(gw: ToolGateway, ctx: ToolContext, run_id: str) -> dict[str, Any]:
    devteam_project = _linked_devteam_project(gw, ctx)
    run = gw.devteam().get_run(run_id)
    if run.get("project_id") != devteam_project:
        raise ToolPermissionDenied("Запуск DEV TEAM относится к другому проекту")
    return run


def _devteam_status(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    return gw.devteam().health()


def _devteam_submit_run(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    devteam_project = _linked_devteam_project(gw, ctx)
    adapter = gw.devteam()
    existing = adapter.find_run_by_tag(devteam_project, params["tag"])
    if existing:
        return {"run_id": existing["id"], "status": existing.get("status"), "adopted": True}
    run = adapter.create_run(devteam_project, params["description"])
    return {"run_id": run["id"], "status": run.get("status"), "adopted": False}


def _devteam_get_run(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    run = _owned_run(gw, ctx, params["run_id"])
    keys = ("id", "status", "current_agent", "attempt", "qa_status", "review_status", "base_commit", "updated_at")
    events = [{"agent": e.get("agent"), "event": e.get("event"), "created_at": e.get("created_at")}
              for e in (run.get("events") or [])[-10:]]
    return {"run": {k: run.get(k) for k in keys}, "events": events}


def _devteam_get_report(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    _owned_run(gw, ctx, params["run_id"])
    return {"report": gw.devteam().get_report(params["run_id"])[:200000]}


def _devteam_approve(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    _owned_run(gw, ctx, params["run_id"])
    return {"response": gw.devteam().approve(params["run_id"], params.get("reason"))}


def _devteam_reject(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    _owned_run(gw, ctx, params["run_id"])
    return {"response": gw.devteam().reject(params["run_id"], params.get("reason"))}


# ---------------------------------------------------------------------- код проекта (агенты разработки)
def _workspace(gw: ToolGateway, ctx: ToolContext) -> Any:
    workspace = (gw.settings.code_workspaces or {}).get(int(ctx.project_id))
    if workspace is None:
        raise ToolError("Для проекта не настроена папка кода (ARCH_AGENT_CODE_WORKSPACES)")
    if not Path(workspace.path).is_dir():
        raise ToolError("Папка кода проекта недоступна")
    return workspace


def _read_code_tree(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from agent_core import codebase
    tree = codebase.scan_tree(Path(_workspace(gw, ctx).path))
    tree["files"] = tree["files"][: int(params.get("max_entries", 400))]
    return tree


def _read_code_files(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from agent_core import codebase
    settings = gw.settings
    root = Path(_workspace(gw, ctx).path)
    try:
        tree = codebase.scan_tree(root)
        data = codebase.read_files(root, tree,
                                   max_files=min(int(params.get("max_files", settings.max_code_files)),
                                                 settings.max_code_files),
                                   max_file_chars=settings.max_code_file_chars,
                                   max_total_chars=min(int(params.get("max_chars", settings.max_code_total_chars)),
                                                       settings.max_code_total_chars),
                                   path_prefix=params.get("path_prefix", ""),
                                   skip_files=int(params.get("skip_files", 0)),
                                   whole_files=bool(params.get("whole_files", False)),
                                   split_files=bool(params.get("split_files", False)))
    except codebase.WorkspaceError as exc:
        raise ToolPermissionDenied(str(exc)) from None
    for doc in data["documents"]:
        doc["text"] = redactor.text(doc.get("text", ""))
        doc["injection_suspected"] = detect_injection(doc["text"])
    return data


def _run_tests(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from agent_core import codebase
    workspace = _workspace(gw, ctx)
    command = workspace.test_command or gw.settings.test_command
    try:
        result = codebase.run_tests(Path(workspace.path), command, float(gw.settings.test_timeout))
    except codebase.WorkspaceError as exc:
        raise ToolError(str(exc)) from None
    result["output"] = redactor.text(result["output"])
    return result


# ---------------------------------------------------------------------- агент «Разработчик»
def _owned_dev_run(gw: ToolGateway, ctx: ToolContext, run_id: str) -> dict[str, Any]:
    from agent_core import developer
    try:
        run = developer.load_run(gw.settings, run_id)
    except developer.DeveloperError as exc:
        raise ToolParamsInvalid(str(exc)) from None
    if run is None:
        raise ToolError(f"Запуск {run_id} не найден")
    if run.get("project_id") != int(ctx.project_id) or run.get("task_id") != ctx.task_id:
        raise ToolPermissionDenied("Запуск агента «Разработчик» относится к другой задаче")
    return run


def _developer_start(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from agent_core import developer
    if ctx.subtask_id is None:
        raise ToolError("Запуск агента «Разработчик» возможен только из подзадачи")
    run_id = developer.run_id_for(ctx.subtask_id)
    existing = developer.load_run(gw.settings, run_id)
    if existing is not None:
        _owned_dev_run(gw, ctx, run_id)
    run = developer.start_run(gw.settings, _workspace(gw, ctx), run_id=run_id, task_id=ctx.task_id,
                              subtask_id=ctx.subtask_id, project_id=ctx.project_id, prompt=params["prompt"])
    keys = ("run_id", "branch", "base_branch", "base_commit", "model", "adopted", "repo_dirty_at_start")
    return {k: run.get(k) for k in keys}


def _developer_get_run(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from agent_core import developer
    _owned_dev_run(gw, ctx, params["run_id"])
    status = developer.run_status(gw.settings, params["run_id"])
    status["run"] = {k: status["run"].get(k) for k in ("run_id", "branch", "base_branch", "status", "started_at")}
    return status


def _developer_finish(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from agent_core import developer
    _owned_dev_run(gw, ctx, params["run_id"])
    data = developer.finish_run(gw.settings, params["run_id"], _workspace(gw, ctx))
    data["diff"] = redactor.text(data["diff"])
    data["tests"]["output"] = redactor.text(data["tests"]["output"])
    return data


def _developer_merge(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from agent_core import developer
    _owned_dev_run(gw, ctx, params["run_id"])
    return developer.merge_run(gw.settings, params["run_id"])


def _developer_discard(gw: ToolGateway, ctx: ToolContext, params: dict[str, Any]) -> dict[str, Any]:
    from agent_core import developer
    _owned_dev_run(gw, ctx, params["run_id"])
    return developer.discard_run(gw.settings, params["run_id"])


RUN_ID = {"type": "string", "pattern": r"^[A-Za-z0-9_-]{6,64}$"}


def builtin_tools() -> list[ToolSpec]:
    obj = lambda props, req: {"type": "object", "properties": props, "required": req,  # noqa: E731
                              "additionalProperties": False}
    return [
        ToolSpec("read_project_metadata", "Сведения о проекте ARCH: описание, участники, список файлов",
                 "project:read", "read", 30, obj({}, []), _read_project_metadata),
        ToolSpec("read_project_documents", "Текст документов проекта ARCH (с лимитами объёма)",
                 "project:read", "read", 120,
                 obj({"max_files": {"type": "integer", "minimum": 1, "maximum": 500}}, []), _read_project_documents),
        ToolSpec("create_report", "Сохранение отчёта как артефакта задачи",
                 "artifacts:write", "write", 30,
                 obj({"name": {"type": "string", "pattern": _SAFE_NAME.pattern},
                      "title": {"type": "string", "maxLength": 200},
                      "kind": {"type": "string", "enum": ["report", "final_report", "devteam_report", "data"]},
                      "content": {"type": "string", "minLength": 1, "maxLength": 2_000_000}},
                     ["name", "content"]), _create_report),
        ToolSpec("devteam_status", "Проверка готовности DEV TEAM", "devteam:read", "read", 20, obj({}, []),
                 _devteam_status),
        ToolSpec("devteam_submit_run", "Передача задачи в DEV TEAM (Developer → QA → Reviewer)",
                 "devteam:submit", "external", 60,
                 obj({"description": {"type": "string", "minLength": 10, "maxLength": 5000},
                      "tag": {"type": "string", "minLength": 5, "maxLength": 120}}, ["description", "tag"]),
                 _devteam_submit_run),
        ToolSpec("devteam_get_run", "Статус и события запуска DEV TEAM", "devteam:read", "read", 30,
                 obj({"run_id": RUN_ID}, ["run_id"]), _devteam_get_run),
        ToolSpec("devteam_get_report", "Отчёт запуска DEV TEAM", "devteam:read", "read", 30,
                 obj({"run_id": RUN_ID}, ["run_id"]), _devteam_get_report),
        ToolSpec("devteam_approve_patch", "Применение patch DEV TEAM к рабочей копии (после решения человека)",
                 "devteam:approve", "risky", 180,
                 obj({"run_id": RUN_ID, "reason": {"type": ["string", "null"], "maxLength": 2000}}, ["run_id"]),
                 _devteam_approve, requires_approval="APPROVED"),
        ToolSpec("devteam_reject_patch", "Отклонение patch DEV TEAM (после решения человека)",
                 "devteam:approve", "risky", 60,
                 obj({"run_id": RUN_ID, "reason": {"type": ["string", "null"], "maxLength": 2000}}, ["run_id"]),
                 _devteam_reject, requires_approval="REJECTED"),
        ToolSpec("read_code_tree", "Структура кода проекта: файлы, языки, тесты (без секретов и служебных папок)",
                 "code:read", "read", 60,
                 obj({"max_entries": {"type": "integer", "minimum": 1, "maximum": 5000}}, []), _read_code_tree),
        ToolSpec("read_code_files", "Текст файлов кода проекта в пределах лимитов (только чтение)",
                 "code:read", "read", 120,
                 obj({"max_files": {"type": "integer", "minimum": 1, "maximum": 500},
                      "path_prefix": {"type": "string", "maxLength": 300},
                      "max_chars": {"type": "integer", "minimum": 500, "maximum": 400000},
                      "skip_files": {"type": "integer", "minimum": 0, "maximum": 100000},
                      "whole_files": {"type": "boolean"},
                      "split_files": {"type": "boolean"}}, []), _read_code_files),
        ToolSpec("run_tests", "Запуск тестов проекта командой из настроек администратора (без секретов окружения)",
                 "tests:run", "external", 1900, obj({}, []), _run_tests),
        ToolSpec("developer_start", "Запуск агента «Разработчик» (Claude) в отдельной рабочей копии проекта",
                 "code:write_branch", "external", 600,
                 obj({"prompt": {"type": "string", "minLength": 10, "maxLength": 60000}}, ["prompt"]),
                 _developer_start),
        ToolSpec("developer_get_run", "Состояние запуска агента «Разработчик»", "code:read", "read", 30,
                 obj({"run_id": RUN_ID}, ["run_id"]), _developer_get_run),
        ToolSpec("developer_finish", "Фиксация изменений агента в его ветке, diff и прогон тестов в рабочей копии",
                 "code:write_branch", "write", 1950, obj({"run_id": RUN_ID}, ["run_id"]), _developer_finish),
        ToolSpec("developer_merge", "Слияние ветки агента «Разработчик» в репозиторий (после решения человека)",
                 "code:merge", "risky", 600, obj({"run_id": RUN_ID}, ["run_id"]), _developer_merge,
                 requires_approval="APPROVED"),
        ToolSpec("developer_discard", "Отказ от изменений агента «Разработчик» (после решения человека)",
                 "code:merge", "risky", 300, obj({"run_id": RUN_ID}, ["run_id"]), _developer_discard,
                 requires_approval="REJECTED"),
    ]


def artifact_path(settings: Any, artifact: dict[str, Any]) -> Path:
    base = settings.artifacts_dir.resolve()
    path = (base / artifact["rel_path"]).resolve()
    if base not in path.parents:
        raise ToolPermissionDenied("Артефакт вне хранилища")
    return path
