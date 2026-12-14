"""Сборка Agent Core: сервисы, управляющий поток, аренда исполнителя, восстановление после перезапуска."""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agent_core import __version__
from agent_core.config import AgentCoreSettings
from agent_core.core.monitor import ProgressMonitor
from agent_core.core.orchestrator import Orchestrator
from agent_core.db import Store
from agent_core.devteam import DevTeamNotConfigured, default_devteam_factory
from agent_core.executors import build_executors
from agent_core.llm import ChatClient, LLMScheduler, OllamaClient
from agent_core.registry import AgentPassport, AgentRegistry, load_profiles
from agent_core.tools import ToolGateway
from agent_core.util import now_iso, redactor

log = logging.getLogger("arch.agent_core")

LEASE_TTL = 30.0
LEASE_RENEW = 10.0


@dataclass
class Services:
    settings: AgentCoreSettings
    store: Store
    registry: AgentRegistry
    llm: LLMScheduler
    tools: ToolGateway
    arch: Any
    wake: Callable[[], None]
    executors: dict[str, Any] = field(default_factory=dict)

    def planning_roles(self, task: dict[str, Any]) -> dict[str, list[AgentPassport]]:
        """Роли, которые Planner может использовать для этой задачи (агент включён, доступен и разрешён)."""
        project_role = self.arch.project_role(int(task["created_by"]), int(task["project_id"]))
        roles: dict[str, list[AgentPassport]] = {}
        for role, agents in self.registry.roles_for_planning().items():
            usable = []
            for agent in agents:
                executor = self.executors.get(agent.executor)
                if executor is None or project_role not in agent.allowed_project_roles:
                    continue
                if executor.planning_available(agent, task):
                    usable.append(agent)
            if usable:
                roles[role] = usable
        return roles

    def available_capabilities(self, task: dict[str, Any]) -> list[str]:
        caps: set[str] = set()
        for agents in self.planning_roles(task).values():
            for agent in agents:
                caps.update(agent.capabilities)
        return sorted(caps)


class AgentCoreRuntime:
    def __init__(self, settings: AgentCoreSettings, arch: Any, *, llm_client: ChatClient | None = None,
                 devteam_factory: Callable[[], Any] | None = None, profiles_dir: Path | None = None,
                 inline: bool = False) -> None:
        self.settings = settings
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(settings.db_path)
        self.store.migrate()
        self.registry = AgentRegistry(self.store, load_profiles(profiles_dir))
        self.registry.sync()
        client = llm_client or OllamaClient(settings.ollama_url, settings.ollama_model, settings.ollama_timeout,
                                            settings.ollama_keep_alive, settings.ollama_num_ctx,
                                            num_predict=settings.ollama_num_predict)
        self.llm = LLMScheduler(client, self.store, max_active=settings.llm_max_active,
                                queue_timeout=settings.llm_queue_timeout, max_prompt_chars=settings.max_prompt_chars,
                                temperature=settings.llm_temperature)
        self.devteam_factory = devteam_factory or default_devteam_factory
        self.tools = ToolGateway(self.store, arch, settings, self.devteam_factory)
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self.services = Services(settings=settings, store=self.store, registry=self.registry, llm=self.llm,
                                 tools=self.tools, arch=arch, wake=self.wake)
        self.services.executors = build_executors(self.services)
        self.orchestrator = Orchestrator(self.services, inline=inline)
        self.monitor = ProgressMonitor(self.services, self.orchestrator)
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.inline = inline
        self.is_leader = False
        self.started_at: str | None = None
        self.last_error: str | None = None
        self.last_tick_at: str | None = None
        self._thread: threading.Thread | None = None
        try:
            self.devteam_factory()
        except DevTeamNotConfigured:
            pass
        except Exception:  # noqa: BLE001
            pass
        redactor.refresh_from_environ()

    # ------------------------------------------------------------------ жизненный цикл
    @property
    def arch(self) -> Any:
        return self.services.arch

    def wake(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.started_at = now_iso()
        self._thread = threading.Thread(target=self._loop, name="agent-core-orchestrator", daemon=True)
        self._thread.start()

    def _become_leader(self) -> None:
        interrupted = self.monitor.recover_on_start()
        self.store.add_event(None, None, "runtime_started",
                             f"Agent Core {__version__} запущен ({self.owner}); прерванных запросов к модели: "
                             f"{interrupted}", {"owner": self.owner})
        self.monitor.check()

    def _loop(self) -> None:
        last_lease = 0.0
        last_monitor = 0.0
        while not self._stop_event.is_set():
            worked = False
            try:
                if time.monotonic() - last_lease >= LEASE_RENEW:
                    leader = self.store.acquire_lease(self.owner, LEASE_TTL)
                    if leader and not self.is_leader:
                        self.is_leader = True
                        self._become_leader()
                    self.is_leader = leader
                    last_lease = time.monotonic()
                if self.is_leader:
                    if time.monotonic() - last_monitor >= self.settings.monitor_interval:
                        worked |= self.monitor.check()
                        last_monitor = time.monotonic()
                    worked |= self.orchestrator.tick()
                    self.last_tick_at = now_iso()
                self.last_error = None
            except Exception as exc:  # noqa: BLE001 — цикл не должен останавливаться
                log.exception("Agent Core loop error")
                self.last_error = redactor.text(f"{type(exc).__name__}: {exc}")[:500]
            self._wake_event.wait(0.05 if worked else self.settings.poll_interval)
            self._wake_event.clear()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop_event.set()
        self.wake()
        if self._thread:
            self._thread.join(timeout=timeout)
        self.orchestrator.shutdown()
        self.llm.close()
        self.tools.close()
        try:
            self.store.release_lease(self.owner)
        except Exception:  # noqa: BLE001
            pass

    def run_until_idle(self, max_ticks: int = 400) -> int:
        """Синхронный режим (тесты, демонстрация): крутит Monitor + Orchestrator, пока есть работа."""
        if not self.is_leader:
            if not self.store.acquire_lease(self.owner, LEASE_TTL):
                raise RuntimeError("Исполнитель Agent Core уже запущен другим процессом")
            self.is_leader = True
            self._become_leader()
        ticks = 0
        for ticks in range(1, max_ticks + 1):
            worked = self.monitor.check()
            worked |= self.orchestrator.tick()
            if not worked and not self.orchestrator.inflight():
                break
            if not self.inline:
                time.sleep(0.02)
        return ticks

    # ------------------------------------------------------------------ состояние
    def status(self) -> dict[str, Any]:
        try:
            self.devteam_factory()
            devteam_configured = True
        except Exception:  # noqa: BLE001
            devteam_configured = False
        return {
            "version": __version__,
            "running": bool(self._thread and self._thread.is_alive()) or self.inline,
            "leader": self.is_leader,
            "started_at": self.started_at,
            "last_tick_at": self.last_tick_at,
            "last_error": self.last_error,
            "schema_version": self.store.schema_version(),
            "llm": {**self.llm.status(), "health": self.llm.health()},
            "devteam_configured": devteam_configured,
            "settings": {"plan_approval": self.settings.plan_approval,
                         "result_approval": self.settings.result_approval,
                         "worker_threads": self.settings.worker_threads,
                         "max_subtasks": self.settings.max_subtasks,
                         "num_ctx": self.settings.ollama_num_ctx,
                         "num_predict": self.settings.ollama_num_predict},
        }

    @property
    def service(self) -> "Any":
        from agent_core.service import AgentCoreService
        return AgentCoreService(self)
