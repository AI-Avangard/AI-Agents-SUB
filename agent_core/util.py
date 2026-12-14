"""Общие функции: время, идентификаторы, JSON и удаление секретов из журналов."""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def now_iso() -> str:
    return iso(utcnow())  # type: ignore[return-value]


def after_seconds(seconds: float) -> str:
    return iso(utcnow() + timedelta(seconds=max(0.0, float(seconds))))  # type: ignore[return-value]


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def age_seconds(value: str | None) -> float | None:
    dt = parse_iso(value)
    return None if dt is None else (utcnow() - dt).total_seconds()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def loads(value: str | None, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def truncate(text: str, limit: int, marker: str = "\n…[обрезано]") -> str:
    text = text or ""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(marker))] + marker


class Redactor:
    """Убирает значения секретов из текста событий, журналов и отчётов.

    Значения берутся из переменных окружения, в названии которых есть
    TOKEN / SECRET / PASSWORD / API_KEY, и из явно переданных строк.
    """

    SENSITIVE_NAME = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY)", re.IGNORECASE)
    HEADER_PATTERN = re.compile(r"(X-ARCH-Internal-Token\s*[:=]\s*)(\S+)", re.IGNORECASE)
    MASK = "[СКРЫТО]"

    def __init__(self, values: Iterable[str] = ()) -> None:
        self._values: list[str] = []
        for value in values:
            self.add(value)

    @classmethod
    def from_environ(cls, environ: dict[str, str] | None = None) -> "Redactor":
        env = os.environ if environ is None else environ
        return cls(v for k, v in env.items() if cls.SENSITIVE_NAME.search(k))

    def refresh_from_environ(self, environ: dict[str, str] | None = None) -> None:
        """Добавляет секреты, появившиеся в окружении позже (например, после загрузки .env)."""
        env = os.environ if environ is None else environ
        for key, value in env.items():
            if self.SENSITIVE_NAME.search(key):
                self.add(value)

    def add(self, value: str | None) -> None:
        value = (value or "").strip()
        if len(value) >= 8 and value not in self._values:
            self._values.append(value)
            self._values.sort(key=len, reverse=True)

    def text(self, value: str) -> str:
        if not isinstance(value, str) or not value:
            return value
        for secret in self._values:
            if secret in value:
                value = value.replace(secret, self.MASK)
        return self.HEADER_PATTERN.sub(lambda m: m.group(1) + self.MASK, value)

    def obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: (self.MASK if isinstance(k, str) and self.SENSITIVE_NAME.search(k) and v else self.obj(v))
                    for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.obj(v) for v in value]
        return value


# Единый экземпляр процесса. Runtime дополняет его при запуске.
redactor = Redactor.from_environ()
