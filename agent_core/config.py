"""Настройки Agent Core. Все параметры задаются переменными ARCH_AGENT_* в .env ARCH."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


def _get(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name)
    return default if value is None or str(value).strip() == "" else str(value).strip()


def _float(env: Mapping[str, str], name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(_get(env, name, str(default)))
    except ValueError:
        value = default
    return min(high, max(low, value))


def _int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    return int(_float(env, name, default, low, high))


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    return _get(env, name, "1" if default else "0").lower() in {"1", "true", "yes", "on", "да"}


APPROVAL_MODES = {"always", "risky", "never"}


@dataclass
class CodeWorkspace:
    """Локальная папка с кодом, привязанная администратором к проекту ARCH (ARCH_AGENT_CODE_WORKSPACES)."""

    project_id: int
    path: Path
    test_command: str = ""


def parse_code_workspaces(raw: str) -> dict[int, CodeWorkspace]:
    """Формат: «10=D:\\repo\\app;11=D:\\repo\\other|python -m pytest -q».

    После «|» — своя команда тестов для проекта (иначе ARCH_AGENT_TEST_COMMAND).
    Несуществующие папки и неверные записи пропускаются: агенты для такого проекта просто недоступны.
    """
    result: dict[int, CodeWorkspace] = {}
    for item in (raw or "").split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        key, _, rest = item.partition("=")
        path_text, _, command = rest.partition("|")
        try:
            project_id = int(key.strip())
        except ValueError:
            continue
        path_text = path_text.strip().strip('"')
        if not path_text:
            continue
        path = Path(path_text).expanduser()
        if not path.is_absolute() or not path.is_dir():
            continue
        result[project_id] = CodeWorkspace(project_id, path.resolve(), command.strip())
    return result


@dataclass
class AgentCoreSettings:
    data_dir: Path
    enabled: bool = True

    # Локальная модель (одна Qwen на все роли)
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:14b"
    ollama_timeout: float = 300.0
    ollama_keep_alive: str = "10m"
    ollama_num_ctx: int = 16384
    ollama_num_predict: int = 4096
    llm_temperature: float = 0.1

    # LLM Scheduler
    llm_max_active: int = 1
    llm_queue_timeout: float = 1800.0
    max_prompt_chars: int = 30000

    # Исполнение
    worker_threads: int = 2
    poll_interval: float = 1.0
    monitor_interval: float = 5.0
    max_subtasks: int = 8
    max_plan_attempts: int = 2
    max_phase_attempts: int = 3
    retry_backoff_seconds: float = 5.0
    waiting_agent_timeout: float = 900.0
    waiting_agent_recheck: float = 15.0
    stuck_grace_seconds: float = 120.0

    # Подтверждения человеком: always | risky | never
    plan_approval: str = "risky"
    result_approval: str = "risky"

    # Документы проекта
    max_document_chars: int = 12000
    max_documents_total_chars: int = 30000
    max_documents: int = 20

    # DEV TEAM
    devteam_poll_interval: float = 5.0
    devteam_run_timeout: float = 7200.0

    # Агенты разработки и тестирования (Code Context, Test Runner)
    code_workspaces: dict = field(default_factory=dict)  # project_id -> CodeWorkspace
    test_command: str = "python -m unittest discover -s tests"
    test_timeout: float = 600.0
    max_code_files: int = 40
    max_code_file_chars: int = 8000
    max_code_total_chars: int = 24000
    max_code_chunks: int = 30

    # Агент «Разработчик» (Claude Agent SDK в отдельном окружении, работает в git worktree)
    developer_python: Path | None = None  # python окружения с claude-agent-sdk
    developer_provider: str = "anthropic"  # anthropic (облако, платно) | ollama (локально, бесплатно)
    developer_model: str = "claude-opus-5-5"
    developer_effort: str = "high"
    developer_max_turns: int = 80
    developer_max_budget_usd: float = 5.0
    developer_timeout: float = 3600.0
    developer_poll_interval: float = 15.0

    extra: dict = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "agent_core.sqlite3"

    @property
    def artifacts_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def developer_dir(self) -> Path:
        """Запуски агента «Разработчик»: журналы, результаты и рабочие копии (worktree)."""
        return self.data_dir / "developer"


def load_settings(arch_data_dir: Path | str, env: Mapping[str, str] | None = None) -> AgentCoreSettings:
    env = os.environ if env is None else env
    base = Path(arch_data_dir).resolve()
    data_dir = Path(_get(env, "ARCH_AGENT_DATA_DIR", str(base / "agent_core")))
    if not data_dir.is_absolute():
        data_dir = (base / data_dir).resolve()

    ollama_url = _get(env, "ARCH_AGENT_OLLAMA_URL", "") or _get(env, "ARCH_OLLAMA_URL", "http://127.0.0.1:11434")
    plan_approval = _get(env, "ARCH_AGENT_PLAN_APPROVAL", "risky").lower()
    result_approval = _get(env, "ARCH_AGENT_RESULT_APPROVAL", "risky").lower()
    developer_effort = _get(env, "ARCH_AGENT_DEVELOPER_EFFORT", "high").lower()
    developer_provider = _get(env, "ARCH_AGENT_DEVELOPER_PROVIDER", "anthropic").lower()
    if developer_provider not in DEVELOPER_PROVIDERS:
        developer_provider = "anthropic"
    default_dev_model = "qwen3-coder:30b" if developer_provider == "ollama" else "claude-opus-5-5"

    settings = AgentCoreSettings(
        data_dir=data_dir,
        enabled=_bool(env, "ARCH_AGENT_ENABLED", True),
        ollama_url=ollama_url.rstrip("/"),
        ollama_model=_get(env, "ARCH_AGENT_OLLAMA_MODEL", _get(env, "ARCH_OLLAMA_MODEL", "qwen2.5:14b")),
        ollama_timeout=_float(env, "ARCH_AGENT_OLLAMA_TIMEOUT_SECONDS", 300, 10, 3600),
        ollama_keep_alive=_get(env, "ARCH_AGENT_OLLAMA_KEEP_ALIVE", "10m"),
        ollama_num_ctx=_int(env, "ARCH_AGENT_OLLAMA_NUM_CTX", 16384, 2048, 131072),
        ollama_num_predict=_int(env, "ARCH_AGENT_OLLAMA_NUM_PREDICT", 4096, 256, 32768),
        llm_max_active=_int(env, "ARCH_AGENT_LLM_MAX_ACTIVE", 1, 1, 8),
        llm_queue_timeout=_float(env, "ARCH_AGENT_LLM_QUEUE_TIMEOUT_SECONDS", 1800, 5, 86400),
        max_prompt_chars=_int(env, "ARCH_AGENT_MAX_PROMPT_CHARS", 30000, 2000, 400000),
        worker_threads=_int(env, "ARCH_AGENT_WORKER_THREADS", 2, 1, 16),
        poll_interval=_float(env, "ARCH_AGENT_POLL_INTERVAL_SECONDS", 1.0, 0.05, 60),
        monitor_interval=_float(env, "ARCH_AGENT_MONITOR_INTERVAL_SECONDS", 5.0, 0.05, 600),
        max_subtasks=_int(env, "ARCH_AGENT_MAX_SUBTASKS", 8, 1, 30),
        max_plan_attempts=_int(env, "ARCH_AGENT_MAX_PLAN_ATTEMPTS", 2, 1, 5),
        max_phase_attempts=_int(env, "ARCH_AGENT_MAX_PHASE_ATTEMPTS", 3, 1, 10),
        retry_backoff_seconds=_float(env, "ARCH_AGENT_RETRY_BACKOFF_SECONDS", 5.0, 0, 3600),
        waiting_agent_timeout=_float(env, "ARCH_AGENT_WAITING_AGENT_TIMEOUT_SECONDS", 900, 1, 86400),
        waiting_agent_recheck=_float(env, "ARCH_AGENT_WAITING_AGENT_RECHECK_SECONDS", 15, 0, 3600),
        plan_approval=plan_approval if plan_approval in APPROVAL_MODES else "risky",
        result_approval=result_approval if result_approval in APPROVAL_MODES else "risky",
        max_document_chars=_int(env, "ARCH_AGENT_MAX_DOCUMENT_CHARS", 12000, 500, 500000),
        max_documents_total_chars=_int(env, "ARCH_AGENT_MAX_DOCUMENTS_TOTAL_CHARS", 30000, 1000, 2000000),
        max_documents=_int(env, "ARCH_AGENT_MAX_DOCUMENTS", 20, 1, 500),
        devteam_poll_interval=_float(env, "ARCH_AGENT_DEVTEAM_POLL_SECONDS", 5.0, 0, 600),
        devteam_run_timeout=_float(env, "ARCH_AGENT_DEVTEAM_RUN_TIMEOUT_SECONDS", 7200, 30, 172800),
        code_workspaces=parse_code_workspaces(_get(env, "ARCH_AGENT_CODE_WORKSPACES", "")),
        test_command=_get(env, "ARCH_AGENT_TEST_COMMAND", "python -m unittest discover -s tests"),
        test_timeout=_float(env, "ARCH_AGENT_TEST_TIMEOUT_SECONDS", 600, 10, 1800),
        max_code_files=_int(env, "ARCH_AGENT_MAX_CODE_FILES", 40, 1, 500),
        max_code_file_chars=_int(env, "ARCH_AGENT_MAX_CODE_FILE_CHARS", 8000, 500, 200000),
        max_code_total_chars=_int(env, "ARCH_AGENT_MAX_CODE_TOTAL_CHARS", 24000, 1000, 400000),
        max_code_chunks=_int(env, "ARCH_AGENT_MAX_CODE_CHUNKS", 30, 1, 50),
        developer_python=_developer_python(env, base),
        developer_provider=developer_provider,
        developer_model=_get(env, "ARCH_AGENT_DEVELOPER_MODEL", default_dev_model),
        developer_effort=developer_effort if developer_effort in EFFORT_LEVELS else "high",
        developer_max_turns=_int(env, "ARCH_AGENT_DEVELOPER_MAX_TURNS", 80, 1, 500),
        developer_max_budget_usd=_float(env, "ARCH_AGENT_DEVELOPER_MAX_BUDGET_USD", 5.0, 0.1, 500),
        developer_timeout=_float(env, "ARCH_AGENT_DEVELOPER_TIMEOUT_SECONDS", 3600, 60, 86400),
        developer_poll_interval=_float(env, "ARCH_AGENT_DEVELOPER_POLL_SECONDS", 15, 0, 600),
    )
    return settings


EFFORT_LEVELS = {"low", "medium", "high", "xhigh", "max"}


DEVELOPER_PROVIDERS = ("anthropic", "ollama")


def _developer_python(env: Mapping[str, str], arch_data_dir: Path) -> Path | None:
    """Python окружения с claude-agent-sdk. По умолчанию data/developer/venv (отдельно от окружения ARCH,
    чтобы зависимости SDK не конфликтовали с FastAPI)."""
    raw = _get(env, "ARCH_AGENT_DEVELOPER_PYTHON", "")
    if raw:
        path = Path(raw.strip('"')).expanduser()
    else:
        venv = arch_data_dir / "developer" / "venv"
        path = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return path if path.is_absolute() else (arch_data_dir / path).resolve()
