"""A3 Planner: подзадачи, роли, зависимости. План проверяется детерминированно до сохранения."""
from __future__ import annotations

import re
from collections import deque
from pathlib import Path
from typing import Any

from agent_core.codebase import folder_map, normalize_scope, scan_tree, scope_problem, scopes_overlap
from agent_core.llm import LLMBadResponse
from agent_core.results import SECURITY_PREAMBLE
from agent_core.schema import validate

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


def plan_schema(roles: list[str], max_subtasks: int, for_model: bool = False) -> dict[str, Any]:
    """Схема плана. Для модели — без regex-шаблона (его поддержка зависит от версии Ollama);
    ключи всё равно проверяются validate_plan()."""
    key_schema: dict[str, Any] = {"type": "string", "minLength": 2, "maxLength": 32}
    if not for_model:
        key_schema["pattern"] = KEY_RE.pattern
    return {
        "title": "arch_task_plan",
        "type": "object",
        "properties": {
            "rationale": {"type": "string"},
            "subtasks": {
                "type": "array", "minItems": 1, "maxItems": max_subtasks,
                "items": {
                    "type": "object",
                    "properties": {
                        "key": key_schema,
                        "title": {"type": "string", "minLength": 1, "maxLength": 160},
                        "description": {"type": "string", "minLength": 1, "maxLength": 3000},
                        "role": {"type": "string", "enum": roles},
                        "depends_on": {"type": "array", "maxItems": max_subtasks, "items": {"type": "string"}},
                        "expected_output": {"type": "string", "maxLength": 1000},
                        "scope": {"type": "string", "maxLength": 200},
                    },
                    "required": ["key", "title", "description", "role", "depends_on", "expected_output"],
                },
            },
        },
        "required": ["rationale", "subtasks"],
    }


CODE_ROLES = {"code_context", "code_analysis", "test_design"}
# Роли, для которых пересечение областей — двойная работа модели по одному и тому же коду.
NO_OVERLAP_ROLES = {"code_analysis", "test_design"}


def overlapping_scopes(subtasks: list[dict[str, Any]], code_root: Path | None) -> list[str]:
    """Этапы одной роли не должны разбирать один и тот же код (папку и её подпапку одновременно)."""
    scoped = [s for s in subtasks if s["role"] in NO_OVERLAP_ROLES and (s.get("scope") or "").strip()]
    if code_root is None or len(scoped) < 2:
        return []
    paths = [f["path"] for f in scan_tree(code_root)["files"] if f["text"]]
    errors: list[str] = []
    for index, first in enumerate(scoped):
        for second in scoped[index + 1:]:
            if first["role"] != second["role"]:
                continue
            common = scopes_overlap(paths, first["scope"], second["scope"])
            if common:
                errors.append(
                    f"Подзадачи {first['key']} и {second['key']} (роль {first['role']}): области "
                    f"«{normalize_scope(first['scope'])}» и «{normalize_scope(second['scope'])}» пересекаются "
                    f"({len(common)} общих файлов, например {common[0]}) — этот код разбирался бы дважды. "
                    "Выбери либо папку целиком, либо её подпапки; файлы самой папки без подпапок — область «папка/.»")
    return errors


def validate_plan(plan: dict[str, Any], roles: set[str], max_subtasks: int,
                  code_root: Path | None = None) -> list[str]:
    errors = validate(plan, plan_schema(sorted(roles), max_subtasks))
    if errors:
        return errors
    for sub in plan["subtasks"]:
        scope = (sub.get("scope") or "").strip()
        if not scope:
            continue
        if sub["role"] not in CODE_ROLES:
            errors.append(f"Подзадача {sub['key']}: область кода (scope) допустима только для ролей "
                          + ", ".join(sorted(CODE_ROLES)))
        elif code_root is None:
            errors.append(f"Подзадача {sub['key']}: у проекта нет папки кода, scope не нужен")
        else:
            problem = scope_problem(code_root, scope)
            if problem:
                errors.append(f"Подзадача {sub['key']}: {problem}")
    if errors:
        return errors
    errors += overlapping_scopes(plan["subtasks"], code_root)
    if errors:
        return errors
    subtasks = plan["subtasks"]
    keys = [s["key"] for s in subtasks]
    duplicates = sorted({k for k in keys if keys.count(k) > 1})
    if duplicates:
        errors.append("Повторяющиеся ключи подзадач: " + ", ".join(duplicates))
    known = set(keys)
    for sub in subtasks:
        for dep in sub["depends_on"]:
            if dep == sub["key"]:
                errors.append(f"Подзадача {sub['key']} зависит сама от себя")
            elif dep not in known:
                errors.append(f"Подзадача {sub['key']} зависит от несуществующей {dep}")
    if errors:
        return errors
    # Проверка на циклы (алгоритм Кана)
    indegree = {k: 0 for k in keys}
    children: dict[str, list[str]] = {k: [] for k in keys}
    for sub in subtasks:
        for dep in set(sub["depends_on"]):
            indegree[sub["key"]] += 1
            children[dep].append(sub["key"])
    queue = deque(k for k, n in indegree.items() if n == 0)
    visited = 0
    while queue:
        node = queue.popleft()
        visited += 1
        for child in children[node]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if visited != len(keys):
        errors.append("В плане есть циклические зависимости")
    return errors


def normalize_plan(plan: dict[str, Any], roles: set[str]) -> dict[str, Any]:
    """Убирает дубли зависимостей и добавляет итоговый отчёт, если роль report доступна, а этапа нет."""
    subtasks = [{**s, "depends_on": list(dict.fromkeys(s["depends_on"]))} for s in plan["subtasks"]]
    if "report" in roles and not any(s["role"] == "report" for s in subtasks):
        used = {d for s in subtasks for d in s["depends_on"]}
        sinks = [s["key"] for s in subtasks if s["key"] not in used]
        key = "final_report"
        while any(s["key"] == key for s in subtasks):
            key += "_x"
        subtasks.append({"key": key, "title": "Итоговый отчёт",
                         "description": "Собрать результаты всех этапов в итоговый документ для пользователя.",
                         "role": "report", "depends_on": sinks, "expected_output": "Итоговый отчёт",
                         "auto_added": True})
    return {**plan, "subtasks": subtasks}


class Planner:
    def __init__(self, services: Any) -> None:
        self.s = services

    def run(self, task: dict[str, Any], analysis: dict[str, Any],
            previous_errors: list[str] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        passport = self.s.registry.get("planner")
        roles = self.s.planning_roles(task)
        if not roles:
            raise LLMBadResponse("Нет доступных агентов для планирования")
        schema = plan_schema(sorted(roles), self.s.settings.max_subtasks, for_model=True)
        roles_text = "\n".join(
            f"- роль {role}: " + "; ".join(f"{a.name} — {a.description}" for a in agents)
            for role, agents in sorted(roles.items()))
        prompt = (f"ЗАПРОС ПОЛЬЗОВАТЕЛЯ:\n{task['request'].strip()}\n\n"
                  f"АНАЛИЗ ЗАДАЧИ:\nтип: {analysis.get('task_type')}\nцель: {analysis.get('goal')}\n"
                  f"критерии приёмки: {'; '.join(analysis.get('acceptance_criteria') or [])}\n"
                  f"ограничения: {'; '.join(analysis.get('constraints') or []) or 'нет'}\n"
                  f"не поддерживается системой: {'; '.join(analysis.get('unsupported_needs') or []) or 'нет'}\n\n"
                  f"ДОСТУПНЫЕ РОЛИ АГЕНТОВ:\n{roles_text}\n\n"
                  f"Не больше {self.s.settings.max_subtasks} подзадач.")
        code_map = self.code_map(task, roles)
        if code_map:
            prompt += "\n\n" + code_map
        if previous_errors:
            prompt += ("\n\nПРЕДЫДУЩИЙ ВАРИАНТ ПЛАНА ОТКЛОНЁН ПРОВЕРКОЙ:\n- " + "\n- ".join(previous_errors[:10])
                       + "\nИсправь эти ошибки.")
        prompt += "\n\nОтветь строго JSON по схеме."
        data, meta = self.s.llm.generate_json(system=SECURITY_PREAMBLE + passport.system_prompt, prompt=prompt,
                                              schema=schema, agent_id="planner", task_id=task["id"],
                                              priority=int(task.get("priority", 5)),
                                              timeout=float(passport.timeout))
        return data, {**meta, "roles": sorted(roles)}

    def code_map(self, task: dict[str, Any], roles: dict[str, Any]) -> str:
        """Карта областей кода, чтобы Planner разбил ревью по папкам (только если есть агенты кода)."""
        if not CODE_ROLES & set(roles):
            return ""
        workspace = (self.s.settings.code_workspaces or {}).get(int(task["project_id"]))
        if workspace is None or not Path(workspace.path).is_dir():
            return ""
        budget = int(self.s.settings.max_code_total_chars)
        areas = folder_map(scan_tree(Path(workspace.path)), budget)
        if not areas:
            return ""
        lines = [f"КАРТА КОДА ПРОЕКТА (область → файлов, объём текста, файлов тестов). Один этап с полем scope "
                 f"читает около {budget} символов кода своей области:"]
        for area in areas:
            note = f", {area['note']}" if area.get("note") else ""
            lines.append(f"- {area['scope']}: {area['files']} файлов, ~{area['chars']} символов, "
                         f"тестов {area['tests']}{note}")
        lines.append("Чтобы проверка охватила код, назначай отдельный этап code_analysis на каждую важную область, "
                     "указав её путь в scope ровно как на карте («.» — файлы в корне, «папка/.» — только файлы "
                     "самой папки без подпапок, «папка» — папка со всеми подпапками). Области одной роли не должны "
                     "пересекаться: не назначай одновременно папку и её подпапку. Объединяй мелкие области, крупные дели. "
                     "Для test_design укажи в scope папку тестов или проверяемую область. "
                     "Для остальных ролей scope оставляй пустым.")
        return "\n".join(lines)
