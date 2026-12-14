"""Минимальная проверка JSON Schema (подмножество, достаточное для ответов агентов).

Поддерживаются: type, enum, required, properties, additionalProperties=false,
items, minItems, maxItems, minLength, maxLength, pattern, minimum, maximum.
Внешние зависимости не нужны.
"""
from __future__ import annotations

import re
from typing import Any


def _is_type(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    return True


def validate(instance: Any, schema: dict[str, Any] | None, path: str = "$", limit: int = 30) -> list[str]:
    """Возвращает список ошибок (пустой список — данные соответствуют схеме)."""
    errors: list[str] = []
    if not schema:
        return errors

    expected = schema.get("type")
    if expected:
        names = expected if isinstance(expected, list) else [expected]
        if not any(_is_type(instance, n) for n in names):
            return [f"{path}: ожидается {'/'.join(names)}"]

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: значение {instance!r} не входит в {schema['enum']}")

    if isinstance(instance, str):
        if len(instance) < schema.get("minLength", 0):
            errors.append(f"{path}: строка короче {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: строка длиннее {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: не соответствует шаблону {schema['pattern']}")

    if _is_type(instance, "number"):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: меньше {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: больше {schema['maximum']}")

    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0):
            errors.append(f"{path}: элементов меньше {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: элементов больше {schema['maxItems']}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(instance):
                errors.extend(validate(item, item_schema, f"{path}[{index}]", limit))
                if len(errors) >= limit:
                    break

    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: нет обязательного поля '{key}'")
        properties = schema.get("properties", {})
        for key, value in instance.items():
            if key in properties:
                errors.extend(validate(value, properties[key], f"{path}.{key}", limit))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: лишнее поле '{key}'")
            if len(errors) >= limit:
                break

    return errors[:limit]
