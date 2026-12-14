"""Адаптер к API ARCH AI DEV TEAM (Этап 2 ТЗ). Логику DEV TEAM не копирует.

Используются существующие эндпоинты DEV TEAM v0.1:
  GET  /health/ready
  GET  /api/projects
  GET  /api/runs, POST /api/runs, GET /api/runs/{id}
  GET  /api/runs/{id}/report
  POST /api/runs/{id}/approve, POST /api/runs/{id}/reject
Аутентификация — заголовок X-ARCH-Internal-Token (как в app/dev_team_client.py).
DEV TEAM слушает только loopback; права пользователя проверяет ARCH до вызова.
"""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlsplit

import requests

from agent_core.util import redactor

RUN_TAG_PREFIX = "[ARCH Agent Core:"


class DevTeamError(RuntimeError):
    retryable = False


class DevTeamNotConfigured(DevTeamError):
    pass


class DevTeamAuthError(DevTeamError):
    pass


class DevTeamUnavailable(DevTeamError):
    retryable = True


class DevTeamConflict(DevTeamError):
    pass


class DevTeamNotFound(DevTeamError):
    pass


def run_tag(subtask_id: str) -> str:
    return f"{RUN_TAG_PREFIX} {subtask_id}]"


class DevTeamAdapter:
    def __init__(self, base_url: str | None = None, token: str | None = None, timeout: float = 15.0,
                 session: requests.Session | None = None) -> None:
        self.base_url = (base_url if base_url is not None else os.getenv("ARCH_DEV_TEAM_BASE_URL", "")).strip().rstrip("/")
        self.token = (token if token is not None else os.getenv("ARCH_DEV_TEAM_INTERNAL_TOKEN", "")).strip()
        self.timeout = timeout
        self.session = session or requests.Session()
        if not self.base_url or not self.token:
            raise DevTeamNotConfigured("Интеграция с DEV TEAM не настроена (ARCH_DEV_TEAM_BASE_URL / TOKEN)")
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.path not in {"", "/"}:
            raise DevTeamNotConfigured("Адрес DEV TEAM должен быть локальным (http://127.0.0.1:порт)")
        if len(self.token) < 32:
            raise DevTeamNotConfigured("Внутренний токен DEV TEAM слишком короткий")
        redactor.add(self.token)

    def _request(self, method: str, path: str, *, json_body: dict[str, Any] | None = None,
                 expect_json: bool = True, timeout: float | None = None) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {"X-ARCH-Internal-Token": self.token, "Accept": "application/json"}
        try:
            response = self.session.request(method, url, headers=headers, json=json_body,
                                             timeout=timeout or self.timeout)
        except requests.RequestException:
            raise DevTeamUnavailable("Сервис DEV TEAM недоступен") from None
        if response.status_code in (401, 403):
            raise DevTeamAuthError("DEV TEAM отклонил внутреннюю авторизацию")
        if response.status_code == 404:
            raise DevTeamNotFound(self._detail(response) or "Объект DEV TEAM не найден")
        if response.status_code == 409:
            raise DevTeamConflict(self._detail(response) or "Конфликт состояния в DEV TEAM")
        if response.status_code >= 500:
            raise DevTeamUnavailable(f"DEV TEAM вернул ошибку HTTP {response.status_code}")
        if not response.ok:
            raise DevTeamError(f"DEV TEAM: HTTP {response.status_code}: {self._detail(response)}")
        if not expect_json:
            return response.text
        try:
            return response.json()
        except ValueError:
            raise DevTeamError("DEV TEAM вернул некорректный ответ") from None

    @staticmethod
    def _detail(response: requests.Response) -> str:
        try:
            body = response.json()
            return str(body.get("detail", ""))[:500] if isinstance(body, dict) else ""
        except ValueError:
            return ""

    # ------------------------------------------------------------------ API
    def health(self) -> dict[str, Any]:
        result = self._request("GET", "/health/ready")
        if not isinstance(result, dict):
            raise DevTeamError("Некорректный ответ /health/ready")
        return {"ready": result.get("ready") is True, "model": result.get("model")}

    def list_projects(self) -> list[dict[str, Any]]:
        result = self._request("GET", "/api/projects")
        return result if isinstance(result, list) else []

    def list_runs(self) -> list[dict[str, Any]]:
        result = self._request("GET", "/api/runs")
        return result if isinstance(result, list) else []

    def create_run(self, project_id: str, description: str) -> dict[str, Any]:
        result = self._request("POST", "/api/runs", json_body={"project_id": project_id, "description": description},
                               timeout=30)
        if not isinstance(result, dict) or "id" not in result:
            raise DevTeamError("DEV TEAM не вернул идентификатор запуска")
        return result

    def get_run(self, run_id: str) -> dict[str, Any]:
        result = self._request("GET", f"/api/runs/{run_id}")
        if not isinstance(result, dict):
            raise DevTeamError("Некорректный ответ о запуске DEV TEAM")
        return result

    def get_report(self, run_id: str) -> str:
        return str(self._request("GET", f"/api/runs/{run_id}/report", expect_json=False))

    def approve(self, run_id: str, reason: str | None) -> dict[str, Any]:
        return self._request("POST", f"/api/runs/{run_id}/approve", json_body={"reason": reason}, timeout=120)

    def reject(self, run_id: str, reason: str | None) -> dict[str, Any]:
        return self._request("POST", f"/api/runs/{run_id}/reject", json_body={"reason": reason})

    def find_run_by_tag(self, project_id: str, tag: str) -> dict[str, Any] | None:
        """Ищет уже созданный запуск этой подзадачи — защита от дублей после перезапуска."""
        for run in self.list_runs():
            if run.get("project_id") == project_id and tag in str(run.get("description", "")):
                return run
        return None


def default_devteam_factory() -> DevTeamAdapter:
    return DevTeamAdapter()
