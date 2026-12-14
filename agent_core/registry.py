"""Паспорта агентов (раздел 6.2 ТЗ) и реестр подключаемых агентов.

Новый агент добавляется JSON-файлом в agent_core/profiles/ — без изменения
Orchestrator. Если агенту нужен новый способ исполнения, добавляется класс
в executors.EXECUTOR_CLASSES.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent_core.util import dumps, now_iso

AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{2,48}$")
ROLE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
PROFILES_DIR = Path(__file__).resolve().parent / "profiles"


class PassportError(ValueError):
    pass


@dataclass
class AgentPassport:
    agent_id: str
    name: str
    role: str
    description: str
    executor: str
    group: str = ""
    model: str | None = None
    system_prompt: str = ""
    tools: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    timeout: int = 600
    max_retries: int = 2
    version: str = "0.1.0"
    enabled: bool = True
    capabilities: list[str] = field(default_factory=list)
    planner_visible: bool = False
    dispatchable: bool = True
    core: bool = False
    allowed_project_roles: list[str] = field(default_factory=lambda: ["owner", "member"])
    max_concurrent: int = 1

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AgentPassport":
        known = set(cls.__dataclass_fields__)
        unknown = set(data) - known
        if unknown:
            raise PassportError(f"Неизвестные поля паспорта: {sorted(unknown)}")
        for required in ("agent_id", "name", "role", "description", "executor"):
            if not isinstance(data.get(required), str) or not data[required].strip():
                raise PassportError(f"Поле паспорта '{required}' обязательно")
        if not AGENT_ID_RE.match(data["agent_id"]):
            raise PassportError(f"Недопустимый agent_id: {data['agent_id']}")
        if not ROLE_RE.match(data["role"]):
            raise PassportError(f"Недопустимая роль: {data['role']}")
        passport = cls(**data)
        for list_field in ("tools", "permissions", "capabilities", "allowed_project_roles"):
            value = getattr(passport, list_field)
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise PassportError(f"{passport.agent_id}: поле {list_field} должно быть списком строк")
        if not 5 <= int(passport.timeout) <= 86400:
            raise PassportError(f"{passport.agent_id}: timeout вне диапазона 5..86400")
        if not 0 <= int(passport.max_retries) <= 10:
            raise PassportError(f"{passport.agent_id}: max_retries вне диапазона 0..10")
        if not 1 <= int(passport.max_concurrent) <= 16:
            raise PassportError(f"{passport.agent_id}: max_concurrent вне диапазона 1..16")
        for schema_field in ("input_schema", "output_schema"):
            value = getattr(passport, schema_field)
            if value is not None and not isinstance(value, dict):
                raise PassportError(f"{passport.agent_id}: {schema_field} должен быть объектом JSON Schema")
        return passport

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_profiles(directory: Path | None = None) -> list[AgentPassport]:
    directory = directory or PROFILES_DIR
    passports: list[AgentPassport] = []
    seen: set[str] = set()
    for path in sorted(Path(directory).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise PassportError(f"{path.name}: некорректный JSON ({exc})") from exc
        passport = AgentPassport.from_dict(data)
        if passport.agent_id in seen:
            raise PassportError(f"Повторяющийся agent_id {passport.agent_id} ({path.name})")
        seen.add(passport.agent_id)
        passports.append(passport)
    return passports


class AgentRegistry:
    """Реестр агентов: определения из профилей, флаг enabled хранится в Agent DB."""

    def __init__(self, store: Any, passports: list[AgentPassport]) -> None:
        self.store = store
        self._definitions = {p.agent_id: p for p in passports}

    def sync(self) -> None:
        with self.store.tx() as con:
            existing = {r["agent_id"]: r for r in con.execute("SELECT agent_id, enabled, version FROM agents")}
            for passport in self._definitions.values():
                values = (passport.name, passport.role, passport.group, passport.description, passport.executor,
                          passport.model, passport.system_prompt, dumps(passport.tools), dumps(passport.permissions),
                          dumps(passport.input_schema) if passport.input_schema else None,
                          dumps(passport.output_schema) if passport.output_schema else None,
                          int(passport.timeout), int(passport.max_retries), passport.version,
                          dumps(passport.to_dict()), now_iso())
                if passport.agent_id in existing:
                    con.execute(
                        "UPDATE agents SET name=?,role=?,group_code=?,description=?,executor=?,model=?,system_prompt=?,"
                        "tools_json=?,permissions_json=?,input_schema_json=?,output_schema_json=?,timeout_seconds=?,"
                        "max_retries=?,version=?,definition_json=?,updated_at=? WHERE agent_id=?",
                        (*values, passport.agent_id))
                else:
                    con.execute(
                        "INSERT INTO agents(name,role,group_code,description,executor,model,system_prompt,tools_json,"
                        "permissions_json,input_schema_json,output_schema_json,timeout_seconds,max_retries,version,"
                        "definition_json,updated_at,agent_id,enabled) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (*values, passport.agent_id, 1 if passport.enabled else 0))

    def _enabled_flags(self) -> dict[str, bool]:
        return {r["agent_id"]: bool(r["enabled"]) for r in self.store.query("SELECT agent_id, enabled FROM agents")}

    def get(self, agent_id: str) -> AgentPassport | None:
        passport = self._definitions.get(agent_id)
        if passport is None:
            return None
        flags = self._enabled_flags()
        return AgentPassport(**{**passport.to_dict(), "enabled": flags.get(agent_id, passport.enabled)})

    def all(self) -> list[AgentPassport]:
        flags = self._enabled_flags()
        return [AgentPassport(**{**p.to_dict(), "enabled": flags.get(p.agent_id, p.enabled)})
                for p in self._definitions.values()]

    def set_enabled(self, agent_id: str, enabled: bool) -> None:
        if agent_id not in self._definitions:
            raise KeyError(agent_id)
        with self.store.tx() as con:
            con.execute("UPDATE agents SET enabled=?, updated_at=? WHERE agent_id=?",
                        (1 if enabled else 0, now_iso(), agent_id))

    def roles_for_planning(self) -> dict[str, list[AgentPassport]]:
        roles: dict[str, list[AgentPassport]] = {}
        for passport in self.all():
            if passport.enabled and passport.planner_visible and passport.dispatchable:
                roles.setdefault(passport.role, []).append(passport)
        return roles

    def capabilities(self) -> list[str]:
        caps: set[str] = set()
        for passport in self.all():
            if passport.enabled and passport.planner_visible:
                caps.update(passport.capabilities)
        return sorted(caps)
