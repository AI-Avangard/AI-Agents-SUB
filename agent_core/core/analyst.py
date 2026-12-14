"""A2 Task Analyst: тип задачи, цель, ограничения, критерии приёмки, нужные возможности, риск."""
from __future__ import annotations

from typing import Any

from agent_core.llm import LLMBadResponse
from agent_core.results import SECURITY_PREAMBLE
from agent_core.schema import validate

CAPABILITY_TEXT = {
    "project_overview": "сведения о проекте ARCH: описание, участники, список файлов",
    "document_reading": "чтение документов проекта (TXT, MD, CSV, JSON, DOCX, PDF, XLSX)",
    "analysis": "анализ информации, выявление проблем, рисков и рекомендаций",
    "planning": "составление плана работ",
    "research_synthesis": "обобщение собранных сведений",
    "report": "подготовка итогового отчёта",
    "work_plan": "план работ с этапами, исполнителями и зависимостями",
    "documentation": "деловые документы",
    "code_change": "изменение кода в репозитории через DEV TEAM (Developer)",
    "testing": "автоматическое тестирование кода в Docker (QA)",
    "code_review": "независимая проверка изменений (Reviewer)",
    "code_reading": "чтение кода проекта: структура, файлы, тесты (только чтение, без изменений)",
    "code_analysis": "анализ кода: архитектура, ошибки, риски, качество",
    "tech_debt": "оценка технического долга и приоритетов рефакторинга",
    "test_execution": "запуск существующих автотестов проекта и отчёт о результатах",
    "test_design": "проектирование тестов: непокрытые места, тест-кейсы, приоритеты",
    "testing_strategy": "стратегия и план тестирования",
}

NOT_SUPPORTED_YET = (
    "чтение BIM/Revit/IFC/CAD-моделей; проверка по базе нормативов; поиск в интернете; "
    "корпоративная база знаний (RAG) в задачах агентов; изменение кода без привязки проекта к DEV TEAM"
)


def analysis_schema(capabilities: list[str]) -> dict[str, Any]:
    cap_items: dict[str, Any] = {"type": "string"}
    if capabilities:
        cap_items["enum"] = capabilities
    return {
        "title": "arch_task_analysis",
        "type": "object",
        "properties": {
            "summary": {"type": "string", "minLength": 1},
            "task_type": {"type": "string", "enum": ["analysis", "planning", "development", "documentation",
                                                      "research", "review", "other"]},
            "goal": {"type": "string", "minLength": 1},
            "constraints": {"type": "array", "maxItems": 12, "items": {"type": "string"}},
            "acceptance_criteria": {"type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "string"}},
            "required_capabilities": {"type": "array", "maxItems": 12, "items": cap_items},
            "unsupported_needs": {"type": "array", "maxItems": 10, "items": {"type": "string"}},
            "feasible": {"type": "boolean"},
            "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
            "needs_human_plan_approval": {"type": "boolean"},
            "clarifying_questions": {"type": "array", "maxItems": 8, "items": {"type": "string"}},
        },
        "required": ["summary", "task_type", "goal", "constraints", "acceptance_criteria", "required_capabilities",
                     "unsupported_needs", "feasible", "risk_level", "needs_human_plan_approval",
                     "clarifying_questions"],
    }


class TaskAnalyst:
    def __init__(self, services: Any) -> None:
        self.s = services

    def run(self, task: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        passport = self.s.registry.get("task_analyst")
        capabilities = self.s.available_capabilities(task)
        schema = analysis_schema(capabilities)
        caps_text = "\n".join(f"- {c}: {CAPABILITY_TEXT.get(c, c)}" for c in capabilities) or "- нет"
        prompt = (f"ЗАПРОС ПОЛЬЗОВАТЕЛЯ:\n{task['request'].strip()}\n\n"
                  f"ДОСТУПНЫЕ ВОЗМОЖНОСТИ СИСТЕМЫ (required_capabilities — только из этого списка):\n{caps_text}\n\n"
                  f"СИСТЕМА ПОКА НЕ УМЕЕТ: {NOT_SUPPORTED_YET}. Если задача требует этого, перечисли это в "
                  "unsupported_needs. feasible=false — только если без этих возможностей задачу нельзя выполнить "
                  "даже частично.\n\nОтветь строго JSON по схеме.")
        data, meta = self.s.llm.generate_json(system=SECURITY_PREAMBLE + passport.system_prompt, prompt=prompt,
                                              schema=schema, agent_id="task_analyst", task_id=task["id"],
                                              priority=int(task.get("priority", 5)),
                                              timeout=float(passport.timeout))
        errors = validate(data, schema)
        if errors:
            raise LLMBadResponse("Анализ задачи не соответствует схеме: " + "; ".join(errors[:5]))
        return data, meta
