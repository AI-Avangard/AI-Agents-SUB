"""ARCH Agent Core v0.1 внутри ARCH AI: тот же FastAPI, та же сессия, отдельная база агентов.

Если Agent Core не удалось запустить, ARCH продолжает работать: раздел «Агенты»
покажет, что ядро не запущено, а причина будет в журнале ARCH.
"""
from __future__ import annotations

import logging
from pathlib import Path

from agent_core.api import create_agent_core_router as _create_router
from agent_core.arch_source import ArchDataSource
from agent_core.config import load_settings
from agent_core.runtime import AgentCoreRuntime

log = logging.getLogger("arch.agent_core")


def start_agent_core_runtime(arch_db: Path, uploads_dir: Path, data_dir: Path):
    settings = load_settings(data_dir)
    if not settings.enabled:
        log.info("ARCH Agent Core отключён (ARCH_AGENT_ENABLED=0)")
        return None
    try:
        runtime = AgentCoreRuntime(settings, ArchDataSource(arch_db, uploads_dir))
        runtime.start()
        log.info("ARCH Agent Core запущен: база %s, модель %s", settings.db_path, settings.ollama_model)
        return runtime
    except Exception:  # noqa: BLE001 — ARCH должен работать и без ядра агентов
        log.exception("Не удалось запустить ARCH Agent Core")
        return None


def stop_agent_core_runtime(runtime) -> None:
    if runtime is not None:
        runtime.stop()


def create_agent_core_router(current_user_dep):
    return _create_router(current_user_dep)
