"""Итоговый отчёт задачи. Формируется без модели — только из фактических записей Agent DB."""
from __future__ import annotations

from typing import Any

from agent_core.state import STATUS_LABELS_RU

KIND_RU = {"model_claim": "утверждение модели", "action": "действие", "tool_result": "результат инструмента",
           "independent_check": "независимая проверка"}


def _cell(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "/").replace("\n", " ").strip() or "—"


def render_final_report(task: dict[str, Any], subtasks: list[dict[str, Any]], results: dict[str, dict[str, Any]],
                        verification: dict[str, Any], project_name: str, author: str) -> str:
    analysis = task.get("analysis") or {}
    lines = [
        f"# Отчёт по задаче: {task['title']}", "",
        f"- Задача: `{task['id']}`",
        f"- Проект ARCH: {project_name} (#{task['project_id']})",
        f"- Автор: {author}",
        f"- Итог проверки: **{'ПРОЙДЕНА' if verification['verdict'] == 'PASS' else 'НЕ ПРОЙДЕНА'}**",
        "", "## Запрос", "", task["request"].strip(), "",
    ]
    if analysis:
        lines += ["## Анализ задачи (Task Analyst)", "",
                  f"- Тип: {analysis.get('task_type')}", f"- Цель: {analysis.get('goal')}",
                  f"- Риск: {analysis.get('risk_level')}"]
        for title, key in (("Критерии приёмки", "acceptance_criteria"), ("Ограничения", "constraints"),
                           ("Пока не поддерживается системой", "unsupported_needs"),
                           ("Уточняющие вопросы", "clarifying_questions")):
            if analysis.get(key):
                lines += ["", f"**{title}:**"] + [f"- {x}" for x in analysis[key]]
        lines.append("")

    lines += ["## План и исполнение", "", "| № | Этап | Роль | Агент | Статус | Попыток | Итог |",
              "|---|---|---|---|---|---|---|"]
    for index, sub in enumerate(subtasks, start=1):
        payload = (results.get(sub["id"]) or {}).get("result") or {}
        lines.append(f"| {index} | {_cell(sub['title'])} | {_cell(sub['role'])} | {_cell(sub.get('agent_id'))} | "
                     f"{_cell(STATUS_LABELS_RU.get(sub['status'], sub['status']))} | {sub.get('attempt', 0)} | "
                     f"{_cell(payload.get('summary'))} |")
    lines.append("")

    lines += ["## Доказательства", "",
              "Система различает утверждения модели и подтверждённые записи. Утверждения модели требуют проверки "
              "специалистом.", "", "| Этап | Вид | Источник | Ссылка | Описание |", "|---|---|---|---|---|"]
    for sub in subtasks:
        payload = (results.get(sub["id"]) or {}).get("result") or {}
        for item in payload.get("evidence", []):
            lines.append(f"| {_cell(sub['key'])} | {_cell(KIND_RU.get(item['kind'], item['kind']))} | "
                         f"{_cell(item.get('source'))} | {_cell(item.get('ref'))} | {_cell(item.get('description'))} |")
    lines.append("")

    lines += ["## Независимая проверка (Verification Agent)", ""]
    for check in verification["checks"]:
        lines.append(f"- {'✅' if check['passed'] else '❌'} {check['name']}: {check['detail']}")
    for note in verification.get("notes", []):
        lines.append(f"- ⚠️ {note}")
    if verification.get("acceptance_criteria_for_human"):
        lines += ["", "**Критерии приёмки для оценки человеком** (автоматически по смыслу не проверяются):"]
        lines += [f"- [ ] {c}" for c in verification["acceptance_criteria_for_human"]]
    lines.append("")

    warnings = []
    for sub in subtasks:
        payload = (results.get(sub["id"]) or {}).get("result") or {}
        warnings += [f"{sub['key']}: {w}" for w in payload.get("warnings", [])]
    if warnings:
        lines += ["## Предупреждения агентов", ""] + [f"- {w}" for w in warnings] + [""]

    lines += ["---", "_Отчёт сформирован ARCH Agent Core v0.1 без участия модели — из журналов задач, "
                     "инструментов и запросов к модели._", ""]
    return "\n".join(lines)
