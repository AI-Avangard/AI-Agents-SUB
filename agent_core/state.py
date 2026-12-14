"""Единый жизненный цикл задач и подзадач (раздел 6.1 ТЗ) с историей переходов."""
from __future__ import annotations

import sqlite3
from typing import Any, Iterable

from agent_core.util import now_iso, redactor

TASK_STATUSES = (
    "CREATED", "ANALYZING", "PLANNING", "WAITING_APPROVAL", "QUEUED", "RUNNING", "WAITING_AGENT",
    "VERIFYING", "BLOCKED", "COMPLETED", "FAILED", "CANCELLED",
)
TASK_FINAL = {"COMPLETED", "FAILED", "CANCELLED"}

TASK_TRANSITIONS: dict[str | None, set[str]] = {
    None: {"CREATED"},
    "CREATED": {"ANALYZING", "CANCELLED"},
    "ANALYZING": {"PLANNING", "CREATED", "BLOCKED", "FAILED", "CANCELLED"},
    "PLANNING": {"WAITING_APPROVAL", "QUEUED", "BLOCKED", "FAILED", "CANCELLED"},
    "WAITING_APPROVAL": {"QUEUED", "RUNNING", "WAITING_AGENT", "VERIFYING", "COMPLETED", "BLOCKED", "FAILED",
                         "CANCELLED"},
    "QUEUED": {"RUNNING", "CANCELLED", "FAILED"},
    "RUNNING": {"WAITING_AGENT", "WAITING_APPROVAL", "VERIFYING", "BLOCKED", "FAILED", "CANCELLED"},
    "WAITING_AGENT": {"RUNNING", "WAITING_APPROVAL", "VERIFYING", "BLOCKED", "FAILED", "CANCELLED"},
    "VERIFYING": {"COMPLETED", "WAITING_APPROVAL", "BLOCKED", "FAILED", "CANCELLED"},
    "BLOCKED": {"CREATED", "QUEUED", "FAILED", "CANCELLED"},
    "FAILED": {"CREATED", "QUEUED"},          # только через «Повторить»
    "COMPLETED": set(),
    "CANCELLED": set(),
}

SUBTASK_STATUSES = (
    "PENDING", "QUEUED", "RUNNING", "WAITING_AGENT", "WAITING_APPROVAL", "COMPLETED", "FAILED",
    "BLOCKED", "SKIPPED", "CANCELLED",
)
SUBTASK_FINAL = {"COMPLETED", "FAILED", "SKIPPED", "CANCELLED"}
SUBTASK_ACTIVE = {"QUEUED", "RUNNING", "WAITING_AGENT", "WAITING_APPROVAL"}

SUBTASK_TRANSITIONS: dict[str | None, set[str]] = {
    "PENDING": {"QUEUED", "SKIPPED", "CANCELLED", "BLOCKED"},
    "QUEUED": {"RUNNING", "WAITING_AGENT", "BLOCKED", "CANCELLED", "SKIPPED"},
    "WAITING_AGENT": {"QUEUED", "RUNNING", "BLOCKED", "CANCELLED"},
    "RUNNING": {"COMPLETED", "FAILED", "QUEUED", "WAITING_AGENT", "WAITING_APPROVAL", "BLOCKED", "CANCELLED"},
    "WAITING_APPROVAL": {"QUEUED", "RUNNING", "COMPLETED", "FAILED", "BLOCKED", "CANCELLED"},
    "BLOCKED": {"QUEUED", "PENDING", "CANCELLED", "FAILED"},
    "FAILED": {"QUEUED", "PENDING", "CANCELLED"},
    "SKIPPED": {"QUEUED", "PENDING", "CANCELLED"},
    "COMPLETED": set(),
    "CANCELLED": set(),
}

STATUS_LABELS_RU = {
    "CREATED": "Создана", "ANALYZING": "Анализируется", "PLANNING": "Составляется план",
    "WAITING_APPROVAL": "Ожидает подтверждения", "QUEUED": "В очереди", "RUNNING": "Выполняется",
    "WAITING_AGENT": "Ожидает агента", "VERIFYING": "Проверяется результат", "BLOCKED": "Заблокирована",
    "COMPLETED": "Завершена", "FAILED": "Ошибка", "CANCELLED": "Отменена", "PENDING": "Ожидает этапов",
    "SKIPPED": "Пропущена",
}


class InvalidTransition(RuntimeError):
    """Переход запрещён схемой жизненного цикла или статус уже изменился."""


def _check(table: dict[str | None, set[str]], current: str | None, target: str, kind: str) -> None:
    if target not in table.get(current, set()):
        raise InvalidTransition(f"{kind}: переход {current} → {target} запрещён")


def transition_task(con: sqlite3.Connection, task_id: str, target: str, *, reason: str = "",
                    actor: str = "orchestrator", expect: Iterable[str] | None = None,
                    fields: dict[str, Any] | None = None) -> str:
    """Атомарно меняет статус задачи и записывает переход. Возвращает прежний статус."""
    row = con.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise InvalidTransition(f"Задача {task_id} не найдена")
    current = row["status"]
    if expect is not None and current not in set(expect):
        raise InvalidTransition(f"Задача {task_id}: ожидался статус {sorted(set(expect))}, сейчас {current}")
    _check(TASK_TRANSITIONS, current, target, "Задача")
    now = now_iso()
    values: dict[str, Any] = {"status": target, "updated_at": now}
    if target in TASK_FINAL:
        values["finished_at"] = now
    if target == "RUNNING":
        values["started_at"] = now
    allowed = {"error", "summary", "next_attempt_at", "phase_attempts", "task_type", "cancel_requested"}
    for key, value in (fields or {}).items():
        if key not in allowed:
            raise ValueError(f"Поле {key} нельзя менять при переходе")
        values[key] = value
    if target == "RUNNING" and "started_at" in values:
        # время первого запуска не перезаписываем
        started = con.execute("SELECT started_at FROM tasks WHERE id=?", (task_id,)).fetchone()["started_at"]
        if started:
            values.pop("started_at")
    assignments = ",".join(f"{k}=?" for k in values)
    cur = con.execute(f"UPDATE tasks SET {assignments} WHERE id=? AND status=?", [*values.values(), task_id, current])
    if cur.rowcount != 1:
        raise InvalidTransition(f"Задача {task_id}: статус изменился параллельно")
    con.execute("INSERT INTO transitions(task_id,subtask_id,from_status,to_status,reason,actor,created_at) "
                "VALUES(?,?,?,?,?,?,?)", (task_id, None, current, target, redactor.text(reason)[:2000], actor, now))
    return current


def record_task_created(con: sqlite3.Connection, task_id: str, actor: str) -> None:
    con.execute("INSERT INTO transitions(task_id,subtask_id,from_status,to_status,reason,actor,created_at) "
                "VALUES(?,?,?,?,?,?,?)", (task_id, None, None, "CREATED", "Задача создана", actor, now_iso()))


def transition_subtask(con: sqlite3.Connection, subtask_id: str, target: str, *, reason: str = "",
                       actor: str = "orchestrator", expect: Iterable[str] | None = None,
                       fields: dict[str, Any] | None = None) -> str:
    row = con.execute("SELECT task_id, status FROM subtasks WHERE id=?", (subtask_id,)).fetchone()
    if row is None:
        raise InvalidTransition(f"Подзадача {subtask_id} не найдена")
    current = row["status"]
    if expect is not None and current not in set(expect):
        raise InvalidTransition(f"Подзадача {subtask_id}: ожидался статус {sorted(set(expect))}, сейчас {current}")
    _check(SUBTASK_TRANSITIONS, current, target, "Подзадача")
    now = now_iso()
    values: dict[str, Any] = {"status": target, "updated_at": now}
    if target in SUBTASK_FINAL or target == "BLOCKED":
        values["finished_at"] = now
    allowed = {"agent_id", "attempt", "external_ref", "approval_id", "error", "next_attempt_at",
               "waiting_since", "started_at", "heartbeat_at", "finished_at"}
    for key, value in (fields or {}).items():
        if key not in allowed:
            raise ValueError(f"Поле {key} нельзя менять при переходе подзадачи")
        values[key] = value
    assignments = ",".join(f"{k}=?" for k in values)
    cur = con.execute(f"UPDATE subtasks SET {assignments} WHERE id=? AND status=?",
                      [*values.values(), subtask_id, current])
    if cur.rowcount != 1:
        raise InvalidTransition(f"Подзадача {subtask_id}: статус изменился параллельно")
    con.execute("INSERT INTO transitions(task_id,subtask_id,from_status,to_status,reason,actor,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (row["task_id"], subtask_id, current, target, redactor.text(reason)[:2000], actor, now))
    return current
